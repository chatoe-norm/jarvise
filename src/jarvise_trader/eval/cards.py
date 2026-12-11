"""Export schema for decision-time cards, funding, and spot bars.

Prices and rates are canonical decimal strings. The rule is: take the IEEE
round-trip of a stored REAL (``format(value, ".17g")``), parse it as
``Decimal``, and emit ``format(number.normalize(), "f")``. Integers already
in the file stay integers. This is not ``EVAL_REPORT_DECIMALS``.

``generated_at`` on the manifest is not part of ``manifest_digest``.
``excluded`` is. A long target at or below entry, and a short target at or
above entry, is ``target_side``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

SCHEMA_VERSION = 1

CARDS_FILE = "cards.json"
OUTCOMES_FILE = "outcomes.json"
FUNDING_FILE = "funding.json"
SPOT_BARS_FILE = "spot_bars.json"
MANIFEST_FILE = "manifest.json"

FILE_NAMES = {
    "cards": CARDS_FILE,
    "outcomes": OUTCOMES_FILE,
    "funding": FUNDING_FILE,
    "spot_bars": SPOT_BARS_FILE,
}

FORBIDDEN_KEYS = frozenset(
    {
        "qty",
        "notional",
        "loss_at_stop",
        "balance_usdt",
        "pnl_usdt",
        "funding_usdt",
        "pnl",
        "balance",
        "fee_usdt",
        "budget_usdt",
        "risk_pct",
    }
)

_CARD_KEYS = frozenset(
    {
        "id",
        "analysis_id",
        "symbol",
        "side",
        "entry",
        "stop",
        "target",
        "leverage",
        "leverage_capped",
        "uncapped_leverage",
        "created_at_ms",
        "expires_at_ms",
        "kind",
        "cohort",
        "block_reason",
        "confidence",
    }
)
_FUNDING_KEYS = frozenset({"symbol", "at_ms", "rate"})
_SPOT_KEYS = frozenset({"symbol", "interval", "open_time", "open", "high", "low", "close", "volume"})
_MANIFEST_KEYS = frozenset({"schema_version", "generated_at", "coin_trend", "files", "excluded"})
_FILE_ENTRY_KEYS = frozenset({"name", "sha256", "rows"})

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}")
_TOKEN = re.compile(r"[A-Za-z0-9_]{1,64}")
_COHORT = re.compile(r"[A-Za-z0-9_]{1,64}")
_SHA = re.compile(r"[0-9a-f]{64}")
_SIDES = frozenset({"long", "short"})
_KINDS = frozenset({"sent", "blocked"})
_SPOT_INTERVALS = frozenset({"1h", "4h"})
_MS_MAX = 2**62


class EvalSchemaError(ValueError):
    """The export document is not the locked schema. The message is a code."""


@dataclass(frozen=True, slots=True)
class EvalCard:
    """One decision-time card. Outcome columns are not fields of this type."""

    id: str
    analysis_id: str | None
    symbol: str
    side: str
    entry: str
    stop: str
    target: str
    leverage: int
    leverage_capped: bool
    uncapped_leverage: int | None
    created_at_ms: int
    expires_at_ms: int
    kind: str
    cohort: str
    block_reason: str | None
    confidence: str

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "analysis_id": self.analysis_id,
            "symbol": self.symbol,
            "side": self.side,
            "entry": self.entry,
            "stop": self.stop,
            "target": self.target,
            "leverage": self.leverage,
            "leverage_capped": self.leverage_capped,
            "uncapped_leverage": self.uncapped_leverage,
            "created_at_ms": self.created_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "kind": self.kind,
            "cohort": self.cohort,
            "block_reason": self.block_reason,
            "confidence": self.confidence,
        }


@dataclass(frozen=True, slots=True)
class FundingRow:
    """One funding rate known by its event time. ``at_ms`` is that time."""

    symbol: str
    at_ms: int
    rate: str

    def to_json(self) -> dict[str, object]:
        return {"symbol": self.symbol, "at_ms": self.at_ms, "rate": self.rate}


@dataclass(frozen=True, slots=True)
class SpotBar:
    """One spot OHLC bar from the ledger. ``interval`` is ``1h`` or ``4h``."""

    symbol: str
    interval: str
    open_time: int
    open: str
    high: str
    low: str
    close: str
    volume: str

    def to_json(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "interval": self.interval,
            "open_time": self.open_time,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }


def format_stored_number(value: object) -> str:
    """Return the canonical decimal text for a SQLite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvalSchemaError("decimal_type")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EvalSchemaError("non_finite")
        raw: object = format(value, ".17g")
    else:
        raw = value
    try:
        number = Decimal(raw)  # type: ignore[arg-type]
    except (InvalidOperation, ValueError):
        raise EvalSchemaError("decimal_type") from None
    if not number.is_finite():
        raise EvalSchemaError("non_finite")
    return format(number.normalize(), "f")


def parse_canonical_decimal(value: object, *, sign: str) -> str:
    """Accept only the canonical text from ``format_stored_number``."""
    if not isinstance(value, str) or value == "":
        raise EvalSchemaError("decimal_type")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise EvalSchemaError("decimal_type") from None
    if not number.is_finite():
        raise EvalSchemaError("non_finite")
    canonical = format(number.normalize(), "f")
    if value != canonical:
        raise EvalSchemaError("decimal_form")
    if sign == "positive" and number <= 0:
        raise EvalSchemaError("price_not_positive")
    if sign == "non_negative" and number < 0:
        raise EvalSchemaError("negative_number")
    if sign not in {"positive", "non_negative", "any"}:
        raise EvalSchemaError("decimal_sign")
    return canonical


def dump_json(payload: object) -> bytes:
    """Deterministic UTF-8 JSON with a trailing newline."""
    try:
        text = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError):
        raise EvalSchemaError("json_value") from None
    return (text + "\n").encode("ascii")


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def manifest_digest(manifest: Mapping[str, object]) -> str:
    """Hash the manifest without ``generated_at``. ``excluded`` stays in the hash."""
    body = {key: value for key, value in manifest.items() if key != "generated_at"}
    return sha256_bytes(dump_json(body))


def parse_cards_document(payload: object) -> tuple[EvalCard, ...]:
    rows = _rows(payload)
    cards = tuple(_card(row) for row in rows)
    _unique(tuple(card.id for card in cards), "duplicate_id")
    return cards


def parse_funding_document(payload: object) -> tuple[FundingRow, ...]:
    rows = _rows(payload)
    parsed = tuple(_funding(row) for row in rows)
    seen: set[tuple[str, int]] = set()
    for row in parsed:
        key = (row.symbol, row.at_ms)
        if key in seen:
            raise EvalSchemaError("duplicate_funding")
        seen.add(key)
    return parsed


def parse_spot_document(payload: object) -> tuple[SpotBar, ...]:
    rows = _rows(payload)
    parsed = tuple(_spot(row) for row in rows)
    seen: set[tuple[str, str, int]] = set()
    for row in parsed:
        key = (row.symbol, row.interval, row.open_time)
        if key in seen:
            raise EvalSchemaError("duplicate_bar")
        seen.add(key)
    return parsed


def verify_manifest(directory: Path) -> dict[str, object]:
    """Check schema version, file names, row counts, and sha256 bytes.

    Outcome rows are hashed and counted here. Their field schema is checked
    by ``outcomes.validate_outcomes_file``.
    """
    path = directory / MANIFEST_FILE
    try:
        manifest = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise EvalSchemaError("manifest_read") from None
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_KEYS:
        raise EvalSchemaError("manifest_keys")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != SCHEMA_VERSION:
        raise EvalSchemaError("schema_version")
    _excluded_block(manifest.get("excluded"))
    _exact_int(manifest.get("generated_at"), code="generated_at")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(FILE_NAMES):
        raise EvalSchemaError("manifest_files")
    coin_trend = manifest.get("coin_trend")
    if not isinstance(coin_trend, dict):
        raise EvalSchemaError("coin_trend")
    for name, entry in files.items():
        if not isinstance(entry, dict) or set(entry) != _FILE_ENTRY_KEYS:
            raise EvalSchemaError("manifest_file_entry")
        if entry.get("name") != FILE_NAMES[str(name)]:
            raise EvalSchemaError("manifest_name")
        digest = entry.get("sha256")
        if not isinstance(digest, str) or _SHA.fullmatch(digest) is None:
            raise EvalSchemaError("sha256")
        rows = entry.get("rows")
        if type(rows) is not int or rows < 0:
            raise EvalSchemaError("row_count")
        file_path = directory / FILE_NAMES[str(name)]
        try:
            blob = file_path.read_bytes()
        except OSError:
            raise EvalSchemaError("missing_file") from None
        if sha256_bytes(blob) != digest:
            raise EvalSchemaError("sha256_mismatch file=" + FILE_NAMES[str(name)])
        try:
            body = json.loads(blob.decode("ascii"))
        except (UnicodeError, json.JSONDecodeError):
            raise EvalSchemaError("file_json") from None
        if not isinstance(body, dict) or set(body) != {"schema_version", "rows"}:
            raise EvalSchemaError("document_keys")
        if type(body.get("schema_version")) is not int or body["schema_version"] != SCHEMA_VERSION:
            raise EvalSchemaError("schema_version")
        body_rows = body.get("rows")
        if not isinstance(body_rows, list) or len(body_rows) != rows:
            raise EvalSchemaError("row_count")
        for item in body_rows:
            if isinstance(item, dict):
                _reject_forbidden(item)
    parse_cards_document(_load_named(directory, CARDS_FILE))
    parse_funding_document(_load_named(directory, FUNDING_FILE))
    parse_spot_document(_load_named(directory, SPOT_BARS_FILE))
    return manifest


def _excluded_block(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {"promoted_later"}:
        raise EvalSchemaError("excluded")
    count = value.get("promoted_later")
    if type(count) is not int or count < 0:
        raise EvalSchemaError("excluded")


def _load_named(directory: Path, name: str) -> object:
    try:
        return json.loads((directory / name).read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise EvalSchemaError("file_json") from None


def _rows(payload: object) -> list[object]:
    if not isinstance(payload, Mapping) or set(payload) != {"schema_version", "rows"}:
        raise EvalSchemaError("document_keys")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != SCHEMA_VERSION:
        raise EvalSchemaError("schema_version")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise EvalSchemaError("rows_type")
    return list(rows)


def _card(value: object) -> EvalCard:
    row = _object(value, _CARD_KEYS)
    side = _choice(row.get("side"), _SIDES, "side")
    entry = parse_canonical_decimal(row.get("entry"), sign="positive")
    stop = parse_canonical_decimal(row.get("stop"), sign="positive")
    target = parse_canonical_decimal(row.get("target"), sign="positive")
    if side == "long" and Decimal(stop) >= Decimal(entry):
        raise EvalSchemaError("stop_side")
    if side == "short" and Decimal(stop) <= Decimal(entry):
        raise EvalSchemaError("stop_side")
    if side == "long" and Decimal(target) <= Decimal(entry):
        raise EvalSchemaError("target_side")
    if side == "short" and Decimal(target) >= Decimal(entry):
        raise EvalSchemaError("target_side")
    created = _exact_int(row.get("created_at_ms"), code="created_at_ms")
    expires = _exact_int(row.get("expires_at_ms"), code="expires_at_ms")
    if expires < created:
        raise EvalSchemaError("expires_before_created")
    uncapped = row.get("uncapped_leverage")
    return EvalCard(
        id=_token(row.get("id"), _ID, "id"),
        analysis_id=_optional_token(row.get("analysis_id"), _ID, "analysis_id"),
        symbol=_token(row.get("symbol"), _SYMBOL, "symbol"),
        side=side,
        entry=entry,
        stop=stop,
        target=target,
        leverage=_exact_int(row.get("leverage"), code="leverage", minimum=1, maximum=1000),
        leverage_capped=_exact_bool(row.get("leverage_capped")),
        uncapped_leverage=(
            None
            if uncapped is None
            else _exact_int(uncapped, code="uncapped_leverage", minimum=1, maximum=1000)
        ),
        created_at_ms=created,
        expires_at_ms=expires,
        kind=_choice(row.get("kind"), _KINDS, "kind"),
        cohort=_token(row.get("cohort"), _COHORT, "cohort"),
        block_reason=_optional_token(row.get("block_reason"), _TOKEN, "block_reason"),
        confidence=_confidence(row.get("confidence")),
    )


def _funding(value: object) -> FundingRow:
    row = _object(value, _FUNDING_KEYS)
    return FundingRow(
        symbol=_token(row.get("symbol"), _SYMBOL, "symbol"),
        at_ms=_exact_int(row.get("at_ms"), code="at_ms"),
        rate=parse_canonical_decimal(row.get("rate"), sign="any"),
    )


def _spot(value: object) -> SpotBar:
    row = _object(value, _SPOT_KEYS)
    interval = _choice(row.get("interval"), _SPOT_INTERVALS, "interval")
    open_price = parse_canonical_decimal(row.get("open"), sign="positive")
    high = parse_canonical_decimal(row.get("high"), sign="positive")
    low = parse_canonical_decimal(row.get("low"), sign="positive")
    close = parse_canonical_decimal(row.get("close"), sign="positive")
    volume = parse_canonical_decimal(row.get("volume"), sign="non_negative")
    if not (
        Decimal(low) <= Decimal(open_price) <= Decimal(high)
        and Decimal(low) <= Decimal(close) <= Decimal(high)
    ):
        raise EvalSchemaError(
            "bad_ohlc symbol={} interval={} open_time={}".format(
                row.get("symbol") if isinstance(row.get("symbol"), str) else "?",
                interval,
                row.get("open_time") if type(row.get("open_time")) is int else "?",
            )
        )
    return SpotBar(
        symbol=_token(row.get("symbol"), _SYMBOL, "symbol"),
        interval=interval,
        open_time=_exact_int(row.get("open_time"), code="open_time"),
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _confidence(value: object) -> str:
    if value == "confidence_unknown":
        return value
    text = parse_canonical_decimal(value, sign="non_negative")
    if Decimal(text) > 1:
        raise EvalSchemaError("confidence_range")
    return text


def _object(value: object, keys: frozenset[str]) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise EvalSchemaError("row_type")
    _reject_forbidden(value)
    if set(value) != keys:
        raise EvalSchemaError("unknown_key")
    return value


def _reject_forbidden(row: Mapping[str, object]) -> None:
    found = FORBIDDEN_KEYS.intersection(row)
    if found:
        raise EvalSchemaError("forbidden_key " + sorted(found)[0])


def _choice(value: object, allowed: frozenset[str], code: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise EvalSchemaError(code)
    return value


def _token(value: object, pattern: re.Pattern[str], code: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise EvalSchemaError(code)
    return value


def _optional_token(value: object, pattern: re.Pattern[str], code: str) -> str | None:
    if value is None:
        return None
    return _token(value, pattern, code)


def _exact_bool(value: object) -> bool:
    if type(value) is not bool:
        raise EvalSchemaError("bool_type")
    return value


def _exact_int(
    value: object,
    *,
    code: str,
    minimum: int = 0,
    maximum: int = _MS_MAX,
) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise EvalSchemaError(code)
    return value


def _unique(values: Sequence[str], code: str) -> None:
    if len(values) != len(set(values)):
        raise EvalSchemaError(code)
