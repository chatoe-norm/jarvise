"""Validate a caller-supplied market payload. No database and no network.

``jarvise.db`` is refused by file name before any read. Partner, KYC, free-text
PII, and account/position/stop/margin fields are rejected. Spot ledger rows are
accepted only when the caller labels them ``spot`` (or another declared
source). Unlabeled rows are rejected. This module does not open SQLite.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from jarvise_trader.sources import (
    INTERVAL_MS,
    SOURCE_LABELS,
    SourceError,
    label_for,
    require_closed_bar,
    require_interval,
    require_symbol,
)

MAX_PAYLOAD_BYTES = 8_000_000
MAX_DEPTH = 30
MAX_LIST = 100_000
_SAFE_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")
_FORBIDDEN_EXACT = frozenset(
    {
        "account",
        "accounts",
        "address",
        "api_key",
        "available_balance",
        "availablebalance",
        "balance",
        "balances",
        "birth_date",
        "birthdate",
        "chat_id",
        "comment",
        "comments",
        "crosswalletbalance",
        "dob",
        "email",
        "entryprice",
        "equity",
        "first_name",
        "firstname",
        "free_text",
        "freetext",
        "full_name",
        "fullname",
        "income",
        "isolated_margin",
        "isolatedmargin",
        "kyc",
        "last_name",
        "lastname",
        "leverage",
        "liquidation",
        "liquidation_price",
        "liquidationprice",
        "listenkey",
        "maint_margin",
        "maintmargin",
        "margin",
        "marginbalance",
        "margins",
        "memo",
        "message",
        "name",
        "national_id",
        "note",
        "notes",
        "notional",
        "order",
        "orders",
        "passport",
        "phone",
        "position",
        "position_amt",
        "positionamt",
        "positions",
        "positionside",
        "qty",
        "quantity",
        "realized_pnl",
        "realizedpnl",
        "secret",
        "signature",
        "ssn",
        "stop",
        "stop_price",
        "stopprice",
        "stops",
        "telegram_chat_id",
        "text",
        "unrealized_profit",
        "unrealizedprofit",
        "user_id",
        "username",
        "wallet_balance",
        "walletbalance",
    }
)
_TOP_KEYS = frozenset({"as_of_ms", "symbols", "series", "market_technicals"})
_SERIES_KEYS = frozenset({"source", "venue", "price_kind", "symbol", "interval", "bars"})
_BAR_KEYS = frozenset({"open_time", "close_time", "open", "high", "low", "close", "volume"})
_TECHNICAL_KEYS = _BAR_KEYS | frozenset(
    {
        "symbol",
        "timestamp",
        "timeframe",
        "interval",
        "source",
        "venue",
        "price_kind",
        "vwap",
        "atr_14",
        "rsi_14",
        "adx_14",
        "ema_20",
        "ema_200",
        "sma_20",
        "macd_line",
        "macd_signal",
        "macd_hist",
        "bb_mid",
        "bb_upper",
        "bb_lower",
    }
)
_TABLE_KEYS = frozenset({"source", "venue", "price_kind", "rows"})


class FilterError(ValueError):
    """Payload rejected. The message is a reason code, not the field value."""


@dataclass(frozen=True, slots=True)
class FilteredBar:
    """One closed bar. Prices stay ``Decimal`` until a store writes text."""

    open_time: int
    close_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class FilteredSeries:
    """One labeled closed series. ``source`` is never blank."""

    source: str
    venue: str
    price_kind: str
    symbol: str
    interval: str
    bars: tuple[FilteredBar, ...]


@dataclass(frozen=True, slots=True)
class FilteredMarket:
    """In-memory market input after the forbidden-field gate."""

    as_of_ms: int
    symbols: tuple[str, ...]
    series: tuple[FilteredSeries, ...]


def is_forbidden_field(key: str) -> bool:
    """True for partner/KYC prefixes and S2b or PII field names."""
    folded = key.strip().lower()
    if folded.startswith("partner"):
        return True
    return folded in _FORBIDDEN_EXACT


def assert_no_forbidden(node: object, *, depth: int = 0) -> None:
    """Raise ``FilterError`` when a forbidden field is present anywhere."""
    if depth > MAX_DEPTH:
        raise FilterError("payload_too_deep")
    if isinstance(node, Mapping):
        for key, value in node.items():
            if not isinstance(key, str) or is_forbidden_field(key):
                raise FilterError(_field_reason("forbidden_field", key))
            assert_no_forbidden(value, depth=depth + 1)
        return
    if isinstance(node, (list, tuple)):
        if len(node) > MAX_LIST:
            raise FilterError("payload_too_large")
        for item in node:
            assert_no_forbidden(item, depth=depth + 1)
        return
    if isinstance(node, str) and _forbidden_text(node):
        raise FilterError("forbidden_field")


def decimal_text(value: object) -> str:
    """Return a plain decimal string. Floats and non-finite values are rejected."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (str, int, Decimal)):
        raise FilterError("bad_price")
    if isinstance(value, str) and (value == "" or value != value.strip()):
        raise FilterError("bad_price")
    try:
        number = value if isinstance(value, Decimal) else Decimal(value)
    except (InvalidOperation, ValueError):
        raise FilterError("bad_price") from None
    if not number.is_finite() or number < 0:
        raise FilterError("bad_price")
    try:
        as_float = float(number)
    except (OverflowError, ValueError):
        raise FilterError("bad_price") from None
    if not math.isfinite(as_float):
        raise FilterError("bad_price")
    return format(number.normalize(), "f")


def ohlc_consistent(open_price: Decimal, high: Decimal, low: Decimal, close: Decimal) -> bool:
    """True when open and close are inside the high-low range, including equals."""
    return low <= open_price <= high and low <= close <= high


def filter_market_payload(payload: object) -> FilteredMarket:
    """Validate ``payload`` and return labeled closed series."""
    if not isinstance(payload, Mapping):
        raise FilterError("payload_type")
    assert_no_forbidden(payload)
    unknown = set(payload) - _TOP_KEYS
    if unknown:
        raise FilterError(_field_reason("unknown_field", sorted(unknown)[0]))
    if "as_of_ms" not in payload:
        raise FilterError("missing_as_of")
    as_of = _ms(payload.get("as_of_ms"))
    if "series" not in payload and "market_technicals" not in payload:
        raise FilterError("missing_market")
    collected: list[FilteredSeries] = []
    if "series" in payload:
        collected.extend(_parse_series_list(payload.get("series"), as_of))
    if "market_technicals" in payload:
        collected.extend(_parse_technicals(payload.get("market_technicals"), as_of))
    _reject_duplicate_keys(collected)
    symbols = _symbols(payload.get("symbols") if "symbols" in payload else None, collected)
    return FilteredMarket(as_of_ms=as_of, symbols=symbols, series=tuple(collected))


def accept_filtered_snapshot(payload: Mapping[str, object] | str | Path) -> FilteredMarket:
    """Accept an in-memory payload or a caller-provided JSON file."""
    if isinstance(payload, (str, Path)):
        return filter_market_payload(read_filtered_file(Path(payload)))
    return filter_market_payload(payload)


def read_filtered_file(path: Path) -> object:
    """Read JSON from ``path``. A file named ``jarvise.db`` or ``*.db`` is refused."""
    if path.name.lower() == "jarvise.db":
        raise FilterError("refusing_database")
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError:
        raise FilterError("payload_unreadable") from None
    if resolved.name.lower() == "jarvise.db" or resolved.suffix.lower() == ".db":
        raise FilterError("refusing_database")
    if not resolved.is_file():
        raise FilterError("payload_unreadable")
    try:
        data = resolved.read_bytes()
    except OSError:
        raise FilterError("payload_unreadable") from None
    if len(data) > MAX_PAYLOAD_BYTES:
        raise FilterError("payload_too_large")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FilterError("payload_not_json") from None


def _forbidden_text(text: str) -> bool:
    folded = text.strip().lower()
    if folded.startswith("partner_kyc") or folded.startswith("partner_"):
        return True
    return folded in _FORBIDDEN_EXACT


def _field_reason(prefix: str, key: object) -> str:
    if isinstance(key, str) and _SAFE_KEY.fullmatch(key):
        return f"{prefix}:{key}"
    return prefix


def _ms(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise FilterError("bad_time")
    return value


def _parse_series_list(raw: object, as_of: int) -> list[FilteredSeries]:
    if not isinstance(raw, list):
        raise FilterError("series_type")
    return [_parse_series(item, as_of) for item in raw]


def _parse_series(raw: object, as_of: int) -> FilteredSeries:
    if not isinstance(raw, Mapping):
        raise FilterError("series_type")
    unknown = set(raw) - _SERIES_KEYS
    if unknown:
        raise FilterError(_field_reason("unknown_field", sorted(unknown)[0]))
    source, venue, price_kind = _label_from(raw, None)
    symbol = _symbol(raw.get("symbol"))
    interval = _interval(raw.get("interval"))
    bars = _parse_bars(raw.get("bars"), as_of, interval, allow_derived_close=False)
    return FilteredSeries(source, venue, price_kind, symbol, interval, bars)


def _parse_technicals(raw: object, as_of: int) -> list[FilteredSeries]:
    table_source: Mapping[str, object] | None = None
    rows: object
    if isinstance(raw, Mapping):
        unknown = set(raw) - _TABLE_KEYS
        if unknown:
            raise FilterError(_field_reason("unknown_field", sorted(unknown)[0]))
        table_source = raw
        rows = raw.get("rows")
    else:
        rows = raw
    if not isinstance(rows, list):
        raise FilterError("technicals_type")
    grouped: dict[tuple[str, str, str], list[FilteredBar]] = {}
    labels: dict[tuple[str, str, str], tuple[str, str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise FilterError("bad_bar")
        unknown = set(row) - _TECHNICAL_KEYS
        if unknown:
            raise FilterError(_field_reason("unknown_field", sorted(unknown)[0]))
        source, venue, price_kind = _label_from(row, table_source)
        symbol = _symbol(row.get("symbol"))
        interval = _interval(row.get("interval", row.get("timeframe")))
        bar = _parse_bars([row], as_of, interval, allow_derived_close=True)[0]
        key = (source, symbol, interval)
        labels[key] = (venue, price_kind)
        grouped.setdefault(key, []).append(bar)
    series: list[FilteredSeries] = []
    for key in sorted(grouped):
        source, symbol, interval = key
        venue, price_kind = labels[key]
        ordered = _sorted_unique(grouped[key])
        series.append(FilteredSeries(source, venue, price_kind, symbol, interval, ordered))
    return series


def _parse_bars(
    raw: object,
    as_of: int,
    interval: str,
    *,
    allow_derived_close: bool,
) -> tuple[FilteredBar, ...]:
    if not isinstance(raw, list) or not raw:
        raise FilterError("empty_series")
    bars: list[FilteredBar] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise FilterError("bad_bar")
        if not allow_derived_close:
            unknown = set(item) - _BAR_KEYS
            if unknown:
                raise FilterError(_field_reason("unknown_field", sorted(unknown)[0]))
        open_time = item.get("open_time", item.get("timestamp"))
        close_raw = item.get("close_time")
        if close_raw is None and allow_derived_close:
            if isinstance(open_time, bool) or not isinstance(open_time, int):
                raise FilterError("bad_time")
            close_raw = open_time + require_interval(interval) - 1
        try:
            opened, closed = require_closed_bar(open_time, close_raw, interval, as_of)
        except SourceError as exc:
            raise FilterError(str(exc)) from None
        open_price = Decimal(decimal_text(item.get("open")))
        high = Decimal(decimal_text(item.get("high")))
        low = Decimal(decimal_text(item.get("low")))
        close = Decimal(decimal_text(item.get("close")))
        volume = Decimal(decimal_text(item.get("volume")))
        if not ohlc_consistent(open_price, high, low, close):
            raise FilterError("bad_price")
        bars.append(
            FilteredBar(
                open_time=opened,
                close_time=closed,
                open=open_price,
                high=high,
                low=low,
                close=close,
                volume=volume,
            )
        )
    return _sorted_unique(bars)


def _sorted_unique(bars: list[FilteredBar]) -> tuple[FilteredBar, ...]:
    ordered = sorted(bars, key=lambda bar: bar.open_time)
    previous: FilteredBar | None = None
    for bar in ordered:
        if previous is not None and previous.open_time == bar.open_time and previous != bar:
            raise FilterError("bar_conflict")
        previous = bar
    unique: dict[int, FilteredBar] = {bar.open_time: bar for bar in ordered}
    return tuple(unique[key] for key in sorted(unique))


def _label_from(
    raw: Mapping[str, object],
    table: Mapping[str, object] | None,
) -> tuple[str, str, str]:
    """Resolve source, venue, and price kind. A row source beats the table label."""
    if "source" in raw and raw.get("source") not in {None, ""}:
        source = _source_id(raw)
    elif table is not None and "source" in table:
        source = _source_id(table)
    else:
        raise FilterError("unlabeled_source")
    venue, price_kind = label_for(source)
    _expect_label(raw, table, "venue", venue)
    _expect_label(raw, table, "price_kind", price_kind)
    return source, venue, price_kind


def _expect_label(
    raw: Mapping[str, object],
    table: Mapping[str, object] | None,
    key: str,
    expected: str,
) -> None:
    if key in raw:
        if raw.get(key) != expected:
            raise FilterError("source_conflict")
        return
    if table is not None and key in table and table.get(key) != expected:
        raise FilterError("source_conflict")


def _source_id(raw: Mapping[str, object]) -> str:
    source = raw.get("source")
    if not isinstance(source, str) or source not in SOURCE_LABELS:
        raise FilterError("undeclared_source")
    return source


def _symbol(value: object) -> str:
    try:
        return require_symbol(value)
    except SourceError:
        raise FilterError("bad_symbol") from None


def _interval(value: object) -> str:
    if not isinstance(value, str):
        raise FilterError("undeclared_interval")
    if value not in INTERVAL_MS:
        raise FilterError("undeclared_interval")
    return value


def _symbols(raw: object, series: Sequence[FilteredSeries]) -> tuple[str, ...]:
    found = tuple(sorted({item.symbol for item in series}))
    if raw is None:
        return found
    if not isinstance(raw, list):
        raise FilterError("symbols_type")
    try:
        stated = tuple(sorted({require_symbol(item) for item in raw}))
    except SourceError:
        raise FilterError("bad_symbol") from None
    if stated != found:
        raise FilterError("symbol_mismatch")
    return stated


def _reject_duplicate_keys(series: Sequence[FilteredSeries]) -> None:
    seen: set[tuple[str, str, str]] = set()
    for item in series:
        key = (item.source, item.symbol, item.interval)
        if key in seen:
            raise FilterError("duplicate_series")
        seen.add(key)
