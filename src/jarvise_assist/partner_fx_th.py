"""Binance TH USDTTHB ask for partner deposit FX; env fallback. No ledger writes.

Rates are THB per 1 USDT. A higher rate gives the partner fewer USDT for the
same THB. The owner spread (``JARVISE_PARTNER_FX_SPREAD_BPS``) only ever raises
the rate, so it is never in the partner's favour.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal, InvalidOperation
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

RateSource = Literal["binance_th", "env"]
SOURCE_BINANCE_TH: RateSource = "binance_th"
SOURCE_ENV: RateSource = "env"
RATE_SOURCES: frozenset[str] = frozenset({SOURCE_BINANCE_TH, SOURCE_ENV})

TICKER_URL = "https://api.binance.th/api/v1/ticker/bookTicker"
SYMBOL = "USDTTHB"
TIMEOUT_S = 3.0
_USER_AGENT = "JarvisePartnerFX/1.0"
RATE_MIN = Decimal("20")
RATE_MAX = Decimal("80")
RATE_DEFAULT = Decimal("36")
SPREAD_ENV = "JARVISE_PARTNER_FX_SPREAD_BPS"
SPREAD_BPS_MIN = 0
SPREAD_BPS_MAX = 500
SPREAD_BPS_DEFAULT = 0
CACHE_OK_S = 30.0
CACHE_FAIL_S = 15.0
_RATE_QUANT = Decimal("0.00000001")


@dataclass(frozen=True)
class FxQuote:
    """One resolved deposit rate. ``rate`` already includes the spread."""

    base_rate: Decimal
    source: RateSource
    spread_bps: int
    rate: Decimal


@dataclass(frozen=True)
class _CacheEntry:
    base_rate: Decimal
    source: RateSource
    until: float


_cache: _CacheEntry | None = None
_cache_lock = threading.Lock()


def rate_in_bounds(rate: Decimal) -> bool:
    """Finite and within the accepted market band (THB per USDT)."""
    return rate.is_finite() and RATE_MIN <= rate <= RATE_MAX


def _env_thb_per_usdt() -> Decimal:
    """Fallback FX from env. Invalid or outside 20..80 falls back to 36."""
    rate_raw = (os.environ.get("JARVISE_PARTNER_THB_PER_USDT") or str(RATE_DEFAULT)).strip()
    try:
        rate = Decimal(rate_raw)
    except InvalidOperation:
        logger.warning("partner_fx_th env rate invalid; using default")
        return RATE_DEFAULT
    if not rate_in_bounds(rate):
        logger.warning("partner_fx_th env rate outside %s..%s; using default", RATE_MIN, RATE_MAX)
        return RATE_DEFAULT
    # Keep quote tokens short: at most 8 decimals, rounded up (fewer USDT for the partner).
    exponent = rate.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -8:
        rate = rate.quantize(_RATE_QUANT, rounding=ROUND_UP)
    return rate


def _env_spread_bps() -> int:
    """Owner spread from env, 0..500. Invalid means 0; above 500 is capped."""
    raw = (os.environ.get("JARVISE_PARTNER_FX_SPREAD_BPS") or "").strip()
    if not raw:
        return SPREAD_BPS_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        logger.warning("partner_fx_th %s not an integer; using %s", SPREAD_ENV, SPREAD_BPS_DEFAULT)
        return SPREAD_BPS_DEFAULT
    if value < SPREAD_BPS_MIN:
        logger.warning("partner_fx_th %s below %s; using %s", SPREAD_ENV, SPREAD_BPS_MIN, SPREAD_BPS_MIN)
        return SPREAD_BPS_MIN
    if value > SPREAD_BPS_MAX:
        logger.warning("partner_fx_th %s above %s; capped", SPREAD_ENV, SPREAD_BPS_MAX)
        return SPREAD_BPS_MAX
    return value


def spread_bps(conn: Any | None = None) -> int:
    """Owner spread in basis points. Settings first when ``conn`` is readable; else env."""
    if conn is not None:
        try:
            from jarvise_assist import partner_store as ps

            return int(ps.fx_spread_bps(conn))
        except Exception as exc:  # noqa: BLE001
            logger.warning("partner_fx_th settings spread unread type=%s; using env", type(exc).__name__)
    return _env_spread_bps()


def spread_in_bounds(bps: int) -> bool:
    return SPREAD_BPS_MIN <= int(bps) <= SPREAD_BPS_MAX


def apply_spread(base_rate: Decimal, bps: int) -> Decimal:
    """Rate after the owner spread, rounded up (fewer USDT for the partner)."""
    factor = Decimal(1) + Decimal(int(bps)) / Decimal(10000)
    return (base_rate * factor).quantize(_RATE_QUANT, rounding=ROUND_UP)


def _valid_market_rate(raw: Any) -> Decimal | None:
    try:
        rate = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    if not rate_in_bounds(rate):
        return None
    return rate


def _fetch_binance_th_ask() -> Decimal:
    with httpx.Client(timeout=TIMEOUT_S, headers={"User-Agent": _USER_AGENT}) as client:
        resp = client.get(TICKER_URL, params={"symbol": SYMBOL})
        resp.raise_for_status()
        body = resp.json()
    if not isinstance(body, dict):
        raise ValueError("bad_json")
    if str(body.get("symbol") or "") != SYMBOL:
        raise ValueError("wrong_symbol")
    rate = _valid_market_rate(body.get("askPrice"))
    if rate is None:
        raise ValueError("bad_ask")
    return rate


def _resolve_base(ts: float) -> tuple[Decimal, RateSource]:
    global _cache
    entry = _cache
    if entry is not None and ts < entry.until:
        return entry.base_rate, entry.source
    with _cache_lock:
        entry = _cache
        if entry is not None and ts < entry.until:
            return entry.base_rate, entry.source
        try:
            rate = _fetch_binance_th_ask()
            _cache = _CacheEntry(rate, SOURCE_BINANCE_TH, ts + CACHE_OK_S)
            return rate, SOURCE_BINANCE_TH
        except Exception as exc:  # noqa: BLE001
            # Never keep a last-known market value: a failure always means env.
            logger.warning("partner_fx_th fetch failed type=%s; using env rate", type(exc).__name__)
            rate = _env_thb_per_usdt()
            _cache = _CacheEntry(rate, SOURCE_ENV, ts + CACHE_FAIL_S)
            return rate, SOURCE_ENV


def resolve_quote(*, now: float | None = None, conn: Any | None = None) -> FxQuote:
    """Current deposit quote: market or env base rate, plus the owner spread."""
    ts = time.monotonic() if now is None else float(now)
    base, source = _resolve_base(ts)
    bps = spread_bps(conn)
    return FxQuote(base_rate=base, source=source, spread_bps=bps, rate=apply_spread(base, bps))


def resolve_thb_per_usdt(*, now: float | None = None) -> tuple[Decimal, RateSource]:
    """Return (base rate, source) without the spread. Kept for callers that show the market."""
    ts = time.monotonic() if now is None else float(now)
    return _resolve_base(ts)


def clear_fx_cache() -> None:
    """Test helper."""
    global _cache
    with _cache_lock:
        _cache = None
