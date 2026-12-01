"""Binance TH USDTTHB ask for partner deposit FX; env fallback. No ledger writes."""

from __future__ import annotations

import logging
import os
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

RateSource = Literal["binance_th", "env"]
SOURCE_BINANCE_TH: RateSource = "binance_th"
SOURCE_ENV: RateSource = "env"

_TICKER_URL = "https://api.binance.th/api/v1/ticker/bookTicker"
_SYMBOL = "USDTTHB"
_TIMEOUT_S = 3.0
_USER_AGENT = "JarvisePartnerFX/1.0"
_RATE_MIN = Decimal("20")
_RATE_MAX = Decimal("80")
_RATE_DEFAULT = Decimal("36")
_CACHE_OK_S = 30.0
_CACHE_FAIL_S = 15.0

_cache_rate: Decimal | None = None
_cache_source: RateSource | None = None
_cache_until: float = 0.0


def _env_thb_per_usdt() -> Decimal:
    """Server deposit FX. Non-finite or non-positive values fall back to 36."""
    rate_raw = (os.environ.get("JARVISE_PARTNER_THB_PER_USDT") or str(_RATE_DEFAULT)).strip()
    try:
        rate = Decimal(rate_raw)
    except InvalidOperation:
        return _RATE_DEFAULT
    if not rate.is_finite() or rate <= 0:
        return _RATE_DEFAULT
    return rate


def _valid_market_rate(raw: Any) -> Decimal | None:
    try:
        rate = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    if not rate.is_finite():
        return None
    if rate < _RATE_MIN or rate > _RATE_MAX:
        return None
    return rate


def _fetch_binance_th_ask() -> Decimal:
    with httpx.Client(timeout=_TIMEOUT_S, headers={"User-Agent": _USER_AGENT}) as client:
        resp = client.get(_TICKER_URL, params={"symbol": _SYMBOL})
        resp.raise_for_status()
        body = resp.json()
    if not isinstance(body, dict):
        raise ValueError("bad_json")
    if str(body.get("symbol") or "") != _SYMBOL:
        raise ValueError("wrong_symbol")
    rate = _valid_market_rate(body.get("askPrice"))
    if rate is None:
        raise ValueError("bad_ask")
    return rate


def resolve_thb_per_usdt(*, now: float | None = None) -> tuple[Decimal, RateSource]:
    """Return (rate, source). Failures use env; never keep a last-known market value."""
    global _cache_rate, _cache_source, _cache_until
    ts = time.monotonic() if now is None else float(now)
    if _cache_source is not None and _cache_rate is not None and ts < _cache_until:
        return _cache_rate, _cache_source
    try:
        rate = _fetch_binance_th_ask()
        src: RateSource = SOURCE_BINANCE_TH
        _cache_rate = rate
        _cache_source = src
        _cache_until = ts + _CACHE_OK_S
        return rate, src
    except Exception as exc:  # noqa: BLE001
        logger.info("partner_fx_th fetch failed type=%s", type(exc).__name__)
        rate = _env_thb_per_usdt()
        src = SOURCE_ENV
        _cache_rate = rate
        _cache_source = src
        _cache_until = ts + _CACHE_FAIL_S
        return rate, src


def clear_fx_cache() -> None:
    """Test helper."""
    global _cache_rate, _cache_source, _cache_until
    _cache_rate = None
    _cache_source = None
    _cache_until = 0.0
