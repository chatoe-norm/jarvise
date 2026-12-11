"""Outcome-reference rows. Arm adapters do not import this module.

The fields are the later result of a card: status, send time, and the exit.
Money amounts are not fields. ``pnl_usdt`` is not stored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from jarvise_trader.eval.cards import (
    FORBIDDEN_KEYS,
    OUTCOMES_FILE,
    SCHEMA_VERSION,
    EvalSchemaError,
    _exact_int,
    parse_canonical_decimal,
)

_KEYS = frozenset({"id", "status", "sent_at_ms", "exit_at_ms", "exit_px", "exit_reason", "gross_r"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STATUS = re.compile(r"[a-z0-9_]{1,32}")
_REASON = re.compile(r"[a-z0-9_]{1,64}")


class OutcomeSchemaError(ValueError):
    """The outcome reference is not the locked schema. The message is a code."""


@dataclass(frozen=True, slots=True)
class OutcomeRow:
    """One reference result. Decision code does not take this type."""

    id: str
    status: str
    sent_at_ms: int | None
    exit_at_ms: int | None
    exit_px: str | None
    exit_reason: str | None
    gross_r: str | None

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "status": self.status,
            "sent_at_ms": self.sent_at_ms,
            "exit_at_ms": self.exit_at_ms,
            "exit_px": self.exit_px,
            "exit_reason": self.exit_reason,
            "gross_r": self.gross_r,
        }


def parse_outcomes_document(payload: object) -> tuple[OutcomeRow, ...]:
    if not isinstance(payload, Mapping) or set(payload) != {"schema_version", "rows"}:
        raise OutcomeSchemaError("document_keys")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != SCHEMA_VERSION:
        raise OutcomeSchemaError("schema_version")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise OutcomeSchemaError("rows_type")
    parsed = tuple(_row(item) for item in rows)
    if len(parsed) != len({item.id for item in parsed}):
        raise OutcomeSchemaError("duplicate_id")
    return parsed


def validate_outcomes_file(directory: Path) -> tuple[OutcomeRow, ...]:
    try:
        payload = json.loads((directory / OUTCOMES_FILE).read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise OutcomeSchemaError("file_json") from None
    return parse_outcomes_document(payload)


def _row(value: object) -> OutcomeRow:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise OutcomeSchemaError("row_type")
    found = FORBIDDEN_KEYS.intersection(value)
    if found:
        raise OutcomeSchemaError("forbidden_key " + sorted(found)[0])
    if set(value) != _KEYS:
        raise OutcomeSchemaError("unknown_key")
    try:
        exit_px = value.get("exit_px")
        gross_r = value.get("gross_r")
        return OutcomeRow(
            id=_text(value.get("id"), _ID, "id"),
            status=_text(value.get("status"), _STATUS, "status"),
            sent_at_ms=_optional_ms(value.get("sent_at_ms"), "sent_at_ms"),
            exit_at_ms=_optional_ms(value.get("exit_at_ms"), "exit_at_ms"),
            exit_px=None if exit_px is None else parse_canonical_decimal(exit_px, sign="positive"),
            exit_reason=_optional_text(value.get("exit_reason"), _REASON, "exit_reason"),
            gross_r=None if gross_r is None else parse_canonical_decimal(gross_r, sign="any"),
        )
    except EvalSchemaError as exc:
        raise OutcomeSchemaError(str(exc)) from None


def _optional_ms(value: object, code: str) -> int | None:
    if value is None:
        return None
    try:
        return _exact_int(value, code=code)
    except EvalSchemaError as exc:
        raise OutcomeSchemaError(str(exc)) from None


def _text(value: object, pattern: re.Pattern[str], code: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise OutcomeSchemaError(code)
    return value


def _optional_text(value: object, pattern: re.Pattern[str], code: str) -> str | None:
    if value is None:
        return None
    return _text(value, pattern, code)
