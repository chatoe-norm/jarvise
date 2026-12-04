"""Quick execution identity: fingerprints and pure rotation policy.

No I/O and no environment reads. Raw keys and the inner key digest are never
logged, stored, or included in ``repr``.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal

# 128-bit hex prefix. Code constant, not a runtime setting (addendum §3.1).
FP_HEX_LEN = 32

_KEY_TAG = b"jvq-keyfp-v1"
_ACCOUNT_TAG = b"jvq-acctfp-v1"
_FP_SOURCES = frozenset({"uid", "label"})
_INT_FIELDS = frozenset({"credential_era", "cfg_version", "position_gen", "audit_degraded"})
_ACTION_CLASSES = frozenset({"entry", "increase", "protective"})
_ENTRY_INCREASE = _ACTION_CLASSES - {"protective"}

Decision = Literal["allow", "refuse"]


def _digest_hex(tag: bytes, parts: tuple[bytes, ...]) -> str:
    payload = bytearray(tag)
    for part in parts:
        payload.extend(b"\x00")
        payload.extend(part)
    return hashlib.sha256(payload).hexdigest()[:FP_HEX_LEN]


def key_fingerprint(venue: str, api_key: str) -> str:
    """``jvq-keyfp-v1`` fingerprint of an API key. The raw key is not retained."""
    if type(venue) is not str or type(api_key) is not str:
        raise TypeError("venue and api_key must be str")
    inner = hashlib.sha256(api_key.encode("utf-8")).digest()
    return _digest_hex(_KEY_TAG, (venue.encode("utf-8"), inner))


def normalise_account_label(label: str) -> str:
    """NFC, strip, reject ``Cf``, preserve case. Empty after that is refused."""
    if type(label) is not str:
        raise TypeError("account label must be a str")
    text = unicodedata.normalize("NFC", label).strip()
    if any(unicodedata.category(ch) == "Cf" for ch in text):
        raise ValueError("account label contains a format character")
    if text == "":
        raise ValueError("account label is empty")
    return text


def account_fingerprint(venue: str, fp_source: str, value: str) -> str:
    """``jvq-acctfp-v1`` fingerprint. Label values are normalised first; uid values are not."""
    if type(venue) is not str or type(fp_source) is not str or type(value) is not str:
        raise TypeError("venue, fp_source, and value must be str")
    if fp_source not in _FP_SOURCES:
        raise ValueError("fp_source must be uid or label")
    hashed = normalise_account_label(value) if fp_source == "label" else value
    return _digest_hex(
        _ACCOUNT_TAG,
        (venue.encode("utf-8"), fp_source.encode("utf-8"), hashed.encode("utf-8")),
    )


def _as_pending(value: bool | int) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return value == 1
    raise TypeError("rotation_pending must be bool or 0/1")


def rotation_policy(
    rotation_pending: bool | int,
    action_class: str,
    token_era: int | None,
    current_era: int,
) -> Decision:
    """Pure rotation decision. No I/O.

    ``action_class`` must be ``entry``, ``increase``, or ``protective``.
    Any other value (including a different case, an empty string, or a
    non-string) refuses first, before the era and pending rules, so a typo
    cannot slip through while a rotation is pending.

    For those three classes the rules are unchanged, in order: a token era
    that is older or newer than ``current_era`` refuses; a pending rotation
    refuses ``entry`` and ``increase``; otherwise allow. ``token_era`` is
    ``None`` for guard or worker actions.
    """
    if action_class not in _ACTION_CLASSES:
        return "refuse"
    pending = _as_pending(rotation_pending)
    if token_era is not None and token_era != current_era:
        return "refuse"
    if pending and action_class in _ENTRY_INCREASE:
        return "refuse"
    return "allow"


def keys_accepted(
    current_trade_key_fp: str,
    current_read_key_fp: str,
    accepted_trade_key_fp: str,
    accepted_read_key_fp: str,
    rotation_pending: bool | int,
) -> bool:
    """True only when both current fingerprints equal the accepted ones and nothing is pending.

    Stamp fingerprints are not inputs: they are audit-only.
    """
    if _as_pending(rotation_pending):
        return False
    return current_trade_key_fp == accepted_trade_key_fp and current_read_key_fp == accepted_read_key_fp


@dataclass(frozen=True)
class ExecIdentity:
    """Stamp fields carried on a Quick intent. ``stamped_at_ms`` stays in the table only."""

    venue: str
    account_fp: str
    trade_key_fp: str
    read_key_fp: str
    trade_key_id: str
    read_key_id: str
    credential_era: int
    origin: str
    cfg_version: int
    position_gen: int
    audit_degraded: int
    symbol: str
    intent_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExecIdentity:
        expected = {item.name for item in fields(cls)}
        if set(data) != expected:
            raise ValueError("ExecIdentity field mismatch")
        kwargs: dict[str, Any] = {}
        for name in expected:
            value = data[name]
            if name in _INT_FIELDS:
                if type(value) is not int:
                    raise TypeError(name)
            elif type(value) is not str:
                raise TypeError(name)
            kwargs[name] = value
        return cls(**kwargs)
