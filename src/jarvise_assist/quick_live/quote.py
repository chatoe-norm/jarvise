"""Pure quote parser for the Quick spread and mark-last observation. No I/O.

Bodies are Binance USD-M public replies: ``/fapi/v1/ticker/bookTicker``,
``/fapi/v1/premiumIndex`` and ``/fapi/v1/ticker/price``, either the
all-symbols list or one symbol's object. A symbol needs a valid row in all
three bodies to become a quote. A malformed, crossed, or missing row is
counted as an error and never becomes a row, and so is a value longer than
``_MAX_TEXT`` characters, beyond ``_MAX_EXPONENT`` in magnitude, or whose
arithmetic overflows. A stale quote is flagged, not dropped.

``quote_age_ms`` is the REST fetch age the caller measured: local monotonic
time from just before the ``bookTicker`` request to recording the row. It is
not the book row's ``time`` field, which is the last change of that book and
is old on a quiet but current book.

Thresholds come only from the hidden inert registry. The later price-guard
PR reads the same functions.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.quick_live.settings_inert import default_inert_text, parse_stored_inert

PAXG_SYMBOL = "PAXGUSDT"
# Spec §4.4: the seven majors plus PAXG.
# Input bounds, not policy thresholds: exchange prices are short decimal text.
_MAX_TEXT = 40
_MAX_EXPONENT = 30

QUICK_UNIVERSE: tuple[str, ...] = (*ASSIST_SYMBOLS, PAXG_SYMBOL)

BOOK_PATH = "/fapi/v1/ticker/bookTicker"
PREMIUM_PATH = "/fapi/v1/premiumIndex"
PRICE_PATH = "/fapi/v1/ticker/price"

_BPS = Decimal(10000)
_PCT = Decimal(100)
_TWO = Decimal(2)
_BPS_Q = Decimal("0.0001")
_PCT_Q = Decimal("0.000001")

# Writes of these keys re-check the spread ceiling. Other keys do not.
SPREAD_WRITE_KEYS: frozenset[str] = frozenset(
    {"quick_spread_hard_bps", "quick_spread_bps_major", "quick_spread_bps_paxg"}
)


@dataclass(frozen=True)
class Quote:
    """One symbol's top of book, mark and last at one sample time."""

    symbol: str
    bid: Decimal
    ask: Decimal
    spread_bps: Decimal
    mark: Decimal
    last: Decimal
    mark_last_dev_pct: Decimal
    quote_age_ms: int | None
    stale: bool


@dataclass(frozen=True)
class QuoteBatch:
    quotes: tuple[Quote, ...]
    errors: int


@dataclass(frozen=True)
class Thresholds:
    """Registry thresholds. Report only in PR-4a-3; nothing is refused here."""

    spread_bps_major: Decimal
    spread_bps_paxg: Decimal
    spread_pct_of_stop: Decimal
    spread_hard_bps: Decimal
    mark_last_dev_pct: Decimal
    mark_last_dev_pct_paxg: Decimal
    quote_max_age_ms: int

    def spread_limit(self, symbol: str) -> Decimal:
        return self.spread_bps_paxg if symbol == PAXG_SYMBOL else self.spread_bps_major

    def mark_last_limit(self, symbol: str) -> Decimal:
        return self.mark_last_dev_pct_paxg if symbol == PAXG_SYMBOL else self.mark_last_dev_pct


def read_inert(conn: sqlite3.Connection, key: str) -> Any:
    """Stored override or the registry default. A garbled stored value raises."""
    from jarvise_assist.quick_live.fence import load_inert_overrides

    stored = load_inert_overrides(conn)
    if key in stored:
        return parse_stored_inert(key, stored[key])
    return parse_stored_inert(key, default_inert_text(key))


def _merged(overrides: Mapping[str, str], key: str) -> Any:
    if key in overrides:
        return parse_stored_inert(key, overrides[key])
    return parse_stored_inert(key, default_inert_text(key))


def load_thresholds(conn: sqlite3.Connection) -> Thresholds:
    return Thresholds(
        spread_bps_major=_decimal_setting(read_inert(conn, "quick_spread_bps_major")),
        spread_bps_paxg=_decimal_setting(read_inert(conn, "quick_spread_bps_paxg")),
        spread_pct_of_stop=_decimal_setting(read_inert(conn, "quick_spread_pct_of_stop")),
        spread_hard_bps=_decimal_setting(read_inert(conn, "quick_spread_hard_bps")),
        mark_last_dev_pct=_decimal_setting(read_inert(conn, "quick_mark_last_dev_pct")),
        mark_last_dev_pct_paxg=_decimal_setting(read_inert(conn, "quick_mark_last_dev_pct_paxg")),
        quote_max_age_ms=_int_setting(read_inert(conn, "quick_quote_max_age_rest_ms")),
    )


def spread_invariant_reasons(overrides: Mapping[str, str]) -> tuple[str, ...]:
    """``hard_bps`` when the hard ceiling is below either per-symbol threshold."""
    hard = _decimal_setting(_merged(overrides, "quick_spread_hard_bps"))
    major = _decimal_setting(_merged(overrides, "quick_spread_bps_major"))
    paxg = _decimal_setting(_merged(overrides, "quick_spread_bps_paxg"))
    if hard < major or hard < paxg:
        return ("hard_bps",)
    return ()


def require_spread_invariants(key: str, overrides: Mapping[str, str]) -> None:
    """Raise ``ValueError`` starting with ``spread_invariant`` for a bad merge."""
    if key not in SPREAD_WRITE_KEYS:
        return
    reasons = spread_invariant_reasons(overrides)
    if reasons:
        raise ValueError("spread_invariant:" + ",".join(reasons))


def parse_quotes(
    book_body: Any,
    premium_body: Any,
    price_body: Any,
    *,
    age_ms: int | None,
    max_age_ms: int,
    universe: Sequence[str] = QUICK_UNIVERSE,
) -> QuoteBatch:
    """One quote per universe symbol with a valid row in all three bodies.

    ``age_ms`` is the measured fetch age applied to every quote. ``None``
    (unknown) flags the quotes stale. Symbols outside ``universe`` are
    ignored, not counted. ``errors`` counts bad rows and then each universe
    symbol left without a quote, so one bad row can count twice.
    """
    wanted = tuple(dict.fromkeys(universe))
    books, book_errors = _rows_by_symbol(book_body, wanted)
    premiums, premium_errors = _rows_by_symbol(premium_body, wanted)
    prices, price_errors = _rows_by_symbol(price_body, wanted)
    errors = book_errors + premium_errors + price_errors
    quotes: list[Quote] = []
    for symbol in wanted:
        quote = _quote(
            symbol,
            books.get(symbol),
            premiums.get(symbol),
            prices.get(symbol),
            age_ms=age_ms,
            max_age_ms=max_age_ms,
        )
        if quote is None:
            errors += 1
            continue
        quotes.append(quote)
    return QuoteBatch(tuple(quotes), errors)


def quote_flags(
    symbol: str,
    *,
    spread_bps: Decimal | None,
    mark_last_dev_pct: Decimal | None,
    quote_age_ms: int | None,
    thresholds: Thresholds,
) -> tuple[str, ...]:
    """Threshold names a sample is beyond: ``spread``, ``spread_hard``, ``mark_last``, ``stale``.

    ``quick_spread_pct_of_stop`` needs a stop distance and is not evaluated
    on a sample.
    """
    flags: list[str] = []
    if spread_bps is not None:
        if spread_bps > thresholds.spread_limit(symbol):
            flags.append("spread")
        if spread_bps > thresholds.spread_hard_bps:
            flags.append("spread_hard")
    if mark_last_dev_pct is not None and mark_last_dev_pct > thresholds.mark_last_limit(symbol):
        flags.append("mark_last")
    if quote_age_ms is None or quote_age_ms > thresholds.quote_max_age_ms:
        flags.append("stale")
    return tuple(flags)


def decimal_text(value: Decimal) -> str:
    """Plain decimal text without exponent or trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _quote(
    symbol: str,
    book: Mapping[str, Any] | None,
    premium: Mapping[str, Any] | None,
    price: Mapping[str, Any] | None,
    *,
    age_ms: int | None,
    max_age_ms: int,
) -> Quote | None:
    if book is None or premium is None or price is None:
        return None
    bid = _positive(book.get("bidPrice"))
    ask = _positive(book.get("askPrice"))
    mark = _positive(premium.get("markPrice"))
    last = _positive(price.get("price"))
    if bid is None or ask is None or mark is None or last is None:
        return None
    if ask < bid:
        return None
    try:
        mid = (ask + bid) / _TWO
        spread_bps = ((ask - bid) / mid * _BPS).quantize(_BPS_Q)
        dev_pct = (abs(mark - last) / last * _PCT).quantize(_PCT_Q)
    except ArithmeticError:
        return None
    if not spread_bps.is_finite() or not dev_pct.is_finite():
        return None
    age = age_ms if age_ms is None or age_ms >= 0 else 0
    stale = age is None or age > max_age_ms
    return Quote(symbol, bid, ask, spread_bps, mark, last, dev_pct, age, stale)


def _rows_by_symbol(body: Any, wanted: Sequence[str]) -> tuple[dict[str, Mapping[str, Any]], int]:
    """Rows keyed by symbol for ``wanted``. A malformed or duplicated wanted row counts one error."""
    rows: list[Any]
    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        rows = [body]
    else:
        return {}, 1
    wanted_set = set(wanted)
    found: dict[str, Mapping[str, Any]] = {}
    duplicated: set[str] = set()
    errors = 0
    for row in rows:
        if not isinstance(row, dict):
            errors += 1
            continue
        symbol = row.get("symbol")
        if type(symbol) is not str:
            errors += 1
            continue
        if symbol not in wanted_set:
            continue
        if symbol in found:
            duplicated.add(symbol)
            continue
        found[symbol] = row
    for symbol in duplicated:
        del found[symbol]
        errors += 1
    return found, errors


def plausible_decimal(raw: Any) -> Decimal | None:
    """A finite Decimal of price-like size from exchange text, else None.

    Bounds the text length and the exponent so a later ``decimal_text`` can
    never expand a value into a huge string.
    """
    if type(raw) is not str or len(raw) > _MAX_TEXT:
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None
    if not number.is_finite() or abs(number.adjusted()) > _MAX_EXPONENT:
        return None
    return number


def _positive(raw: Any) -> Decimal | None:
    number = plausible_decimal(raw)
    if number is None or number <= 0:
        return None
    return number


def _decimal_setting(value: Any) -> Decimal:
    if type(value) is not Decimal:
        raise ValueError("decimal setting")
    return value


def _int_setting(value: Any) -> int:
    if type(value) is not int:
        raise ValueError("int setting")
    return value
