"""Signed /review reply. hermes-ingest signs. Jobs verifies.

n8n relays the reply to jobs finish or release. Jobs trusts only what this
receipt carries, so a relayed model, usage, output, or error cannot be
swapped, and a reply cannot be applied to another claim or attempt (N1, N3).

The receipt is opaque to n8n: base64url of the canonical JSON, a dot, and
an HMAC-SHA256 hex signature with the ticket key under its own domain, so a
ticket can never pass as a receipt. The JSON never crosses JavaScript as
numbers, so -0.0 and large integers survive unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

from jarvise_intel.ticket import attempt_id_for

_DOMAIN = b"jarvise-review-receipt-v1\n"
_ATTEMPTS = frozenset({"primary", "fallback"})
_BINDING = ("attempt", "attempt_id", "claim_id", "signal_id")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _sign(key: str, body: bytes) -> str:
    return hmac.new(key.encode("utf-8"), _DOMAIN + body, hashlib.sha256).hexdigest()


def issue_receipt(key: str, ticket: Mapping[str, Any], status_code: int, reply: Mapping[str, Any]) -> str:
    """Sign one reply for the verified ticket. The reply's own receipt is not signed."""
    if not key:
        raise ValueError("receipt")
    payload = {name: ticket[name] for name in _BINDING}
    payload["status_code"] = int(status_code)
    payload["reply"] = {name: value for name, value in reply.items() if name != "receipt"}
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=") + "." + _sign(key, body)


def read_receipt(token: object, key: str) -> dict[str, Any] | None:
    """The signed payload, or None when the key, signature, or shape fails."""
    if not isinstance(token, str) or not isinstance(key, str) or key == "":
        return None
    encoded, dot, signature = token.partition(".")
    if dot != "." or encoded == "" or _HEX64.fullmatch(signature) is None:
        # compare_digest raises TypeError on non-ASCII text, so the shape is checked first.
        return None
    try:
        body = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (ValueError, UnicodeError):
        return None
    if not hmac.compare_digest(_sign(key, body), signature):
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    attempt = payload.get("attempt")
    claim_id = payload.get("claim_id")
    signal_id = payload.get("signal_id")
    status = payload.get("status_code")
    reply = payload.get("reply")
    if attempt not in _ATTEMPTS:
        return None
    if not isinstance(claim_id, str) or claim_id == "" or not isinstance(signal_id, str) or signal_id == "":
        return None
    if payload.get("attempt_id") != attempt_id_for(claim_id, str(attempt)):
        return None
    if isinstance(status, bool) or not isinstance(status, int) or not isinstance(reply, dict):
        return None
    return payload
