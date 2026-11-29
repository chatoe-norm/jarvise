"""Declared public kline sources and bar-count rules for the Hermes trader.

S2 does not read ``config/hermes/connect-allowlist.json`` and does not change
``HERMES_EGRESS_ALLOW``. Hosts and paths below are the only kline endpoints
this package will request. No API key, signature, or ``BINANCE_*`` header is
part of a request.

Completeness and fetch length use existing catalog keys only. There is no
``MIN_BARS_15M`` / ``MIN_BARS_5M`` / ``MIN_BARS_1M``.

- ``4h``: max of ``MIN_BARS_4H``, ``LOOKBACK_BARS_4H``, ``EMA200_HISTORY_BARS``,
  ``INDICATOR_BACKFILL_PRE_BARS``, and the EMA/ADX/ATR seed floor.
- ``1h``: max of ``MIN_BARS_1H``, ``EMA200_HISTORY_BARS``,
  ``INDICATOR_BACKFILL_PRE_BARS``, and the seed floor.
- Any other declared interval that is listed in ``INDICATOR_BACKFILL_TFS``
  (defaults include ``1d`` and ``15m``): max of ``EMA200_HISTORY_BARS``,
  ``INDICATOR_BACKFILL_PRE_BARS``, and the seed floor.
- ``5m`` and ``1m`` are not in that backfill list. Their floor is the max of
  ``MIN_BARS_1H`` and the seed floor. ``MIN_BARS_1H`` matches ``EMA_SLOW`` at
  the catalog defaults (200), which is enough to seed EMA200. ADX needs
  ``2 * ADX_PERIOD`` bars. ATR needs ``ATR_PERIOD + 1`` bars.

Pivot windows: ``4h`` and ``1d`` use ``PIVOT_N_4H``. Every lower declared
interval uses ``PIVOT_N_1H``. That does not add a catalog key.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from jarvise_trader.settings import TraderSettings

DECLARED_INTERVALS: tuple[str, ...] = ("1m", "5m", "15m", "1h", "4h", "1d")
INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}
PAGE_LIMIT = 1000
# Catalog history and bar-count keys allow 1..10_000. A valid setting must fit.
MAX_BARS = 10_000
ALLOWED_QUERY = frozenset({"symbol", "interval", "limit", "startTime", "endTime"})
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}")
_MAX_MS = 2**62
# Caller label for spot ledger rows (market_technicals). Not a fetch host.
SPOT_LEDGER_SOURCE = "spot"


class SourceError(ValueError):
    """Fail-closed source, host, path, interval, or parameter rejection."""


@dataclass(frozen=True, slots=True)
class KlineSource:
    """One unauthenticated GET source. ``origin`` is scheme, host, and path."""

    source_id: str
    host: str
    path: str
    venue: str
    price_kind: str

    @property
    def origin(self) -> str:
        return f"https://{self.host}{self.path}"


DECLARED_SOURCES: dict[str, KlineSource] = {
    "binance_spot": KlineSource(
        "binance_spot",
        "api.binance.com",
        "/api/v3/klines",
        "spot",
        "trade",
    ),
    "binance_usdm_perp_trade": KlineSource(
        "binance_usdm_perp_trade",
        "fapi.binance.com",
        "/fapi/v1/klines",
        "usdm_perp",
        "trade",
    ),
    "binance_usdm_perp_mark": KlineSource(
        "binance_usdm_perp_mark",
        "fapi.binance.com",
        "/fapi/v1/markPriceKlines",
        "usdm_perp",
        "mark",
    ),
}

# source id -> (venue, price kind). ``spot`` labels ledger bars as spot trade.
SOURCE_LABELS: dict[str, tuple[str, str]] = {
    source.source_id: (source.venue, source.price_kind) for source in DECLARED_SOURCES.values()
}
SOURCE_LABELS[SPOT_LEDGER_SOURCE] = ("spot", "trade")
ALLOWED_STORE_SOURCES = frozenset(SOURCE_LABELS)


def require_source(source_id: str) -> KlineSource:
    """Return a declared fetch source. Ledger label ``spot`` is not a host."""
    try:
        return DECLARED_SOURCES[source_id]
    except KeyError:
        raise SourceError("undeclared kline source") from None


def require_interval(interval: str) -> int:
    """Return the interval length in milliseconds."""
    try:
        return INTERVAL_MS[interval]
    except KeyError:
        raise SourceError("undeclared interval") from None


def require_symbol(value: object) -> str:
    """Return an uppercase symbol. The value is never copied into errors."""
    if not isinstance(value, str) or _SYMBOL.fullmatch(value) is None:
        raise SourceError("bad_symbol")
    return value


def require_bar_times(open_time: object, close_time: object) -> tuple[int, int]:
    """Return unix-ms open and close. Close must be strictly after open."""
    if isinstance(open_time, bool) or isinstance(close_time, bool):
        raise SourceError("bad_time")
    if not isinstance(open_time, int) or not isinstance(close_time, int):
        raise SourceError("bad_time")
    if open_time < 0 or close_time <= open_time or close_time > _MAX_MS or open_time > _MAX_MS:
        raise SourceError("bad_time")
    return open_time, close_time


def require_closed_bar(
    open_time: object,
    close_time: object,
    interval: str,
    as_of_ms: int | None = None,
) -> tuple[int, int]:
    """Require one interval-aligned bar.

    ``open_time`` sits on the interval grid and ``close_time`` is the last
    millisecond of that bar. When ``as_of_ms`` is set, the bar must already
    be closed (``open_time + step <= as_of_ms``). Omit ``as_of_ms`` to check
    shape only. Reasons are fixed codes and do not include the times.
    """
    step = require_interval(interval)
    opened, closed = require_bar_times(open_time, close_time)
    if opened % step != 0:
        raise SourceError("misaligned_open")
    if closed != opened + step - 1:
        raise SourceError("bad_close_time")
    if as_of_ms is not None:
        if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms < 0:
            raise SourceError("bad_time")
        if opened + step > as_of_ms:
            raise SourceError("bar_not_closed")
    return opened, closed


def label_for(source_id: str) -> tuple[str, str]:
    """Return ``(venue, price_kind)`` for a declared id or the spot ledger label."""
    try:
        return SOURCE_LABELS[source_id]
    except KeyError:
        raise SourceError("undeclared kline source") from None


def assert_public_request(url: str, params: Mapping[str, str]) -> None:
    """Reject any URL or query that is not a declared public kline GET.

    Error text is a fixed reason. It does not include the URL, the query, or
    parameter values. Only the default HTTPS port is accepted: omit it, or
    use 443. Any other port, or a port that does not parse, is rejected.
    """
    if not isinstance(url, str) or not isinstance(params, Mapping):
        raise SourceError("klines url rejected")
    try:
        parsed = urlsplit(url)
        port = parsed.port
        host = parsed.hostname or ""
    except ValueError:
        raise SourceError("klines url rejected") from None
    if parsed.scheme != "https":
        raise SourceError("klines url rejected")
    if parsed.username or parsed.password:
        raise SourceError("klines url rejected")
    if parsed.query or parsed.fragment:
        raise SourceError("klines url rejected")
    if port not in (None, 443):
        raise SourceError("klines url rejected")
    if not any(host == item.host and parsed.path == item.path for item in DECLARED_SOURCES.values()):
        raise SourceError("undeclared klines host or path")
    if set(params) - ALLOWED_QUERY:
        raise SourceError("undeclared klines parameter")
    _require_limit_text(params.get("limit"))
    _require_optional_time(params.get("startTime"))
    _require_optional_time(params.get("endTime"))
    if "symbol" not in params:
        raise SourceError("bad_symbol")
    require_symbol(params.get("symbol"))
    if params.get("interval") not in INTERVAL_MS:
        raise SourceError("undeclared interval")


def closed_window(now_ms: int, interval: str, count: int) -> tuple[int, ...]:
    """Open times of the last ``count`` bars whose close is strictly before ``now_ms``.

    The bar that contains ``now_ms`` is the forming bar and is not included.
    When ``now_ms`` lands on a boundary, that boundary is the forming open.
    """
    step = require_interval(interval)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise SourceError("bad_time")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_BARS:
        raise SourceError("bad_limit")
    forming = now_ms - (now_ms % step)
    start = forming - count * step
    return tuple(start + index * step for index in range(count))


def bars_required(interval: str, settings: TraderSettings) -> int:
    """Closed bars to fetch and the completeness floor. See the module docstring."""
    require_interval(interval)
    if not isinstance(settings, TraderSettings):
        raise SourceError("settings_type")
    backfill = settings.INDICATOR_BACKFILL_TFS
    if not isinstance(backfill, tuple) or any(not isinstance(item, str) for item in backfill):
        raise SourceError("bad_setting")
    seed = _seed_floor(settings)
    history = _as_int(settings.EMA200_HISTORY_BARS)
    pre = _as_int(settings.INDICATOR_BACKFILL_PRE_BARS)
    if interval == "4h":
        return max(
            _as_int(settings.MIN_BARS_4H),
            _as_int(settings.LOOKBACK_BARS_4H),
            history,
            pre,
            seed,
        )
    if interval == "1h":
        return max(_as_int(settings.MIN_BARS_1H), history, pre, seed)
    if interval in backfill:
        return max(history, pre, seed)
    return max(_as_int(settings.MIN_BARS_1H), seed)


def pivot_n_for(interval: str, settings: TraderSettings) -> int:
    """Swing width for ``interval``. ``1d`` shares ``PIVOT_N_4H``."""
    require_interval(interval)
    if not isinstance(settings, TraderSettings):
        raise SourceError("settings_type")
    if interval in {"4h", "1d"}:
        return _as_int(settings.PIVOT_N_4H)
    return _as_int(settings.PIVOT_N_1H)


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SourceError("bad_setting")
    return value


def _seed_floor(settings: TraderSettings) -> int:
    slow = _as_int(settings.EMA_SLOW)
    adx_period = _as_int(settings.ADX_PERIOD)
    atr_period = _as_int(settings.ATR_PERIOD)
    # First ADX is at index 2*period-1, so the series needs 2*period bars.
    # First ATR is at index period, so the series needs period+1 bars.
    return max(slow, adx_period * 2, atr_period + 1)


def _require_limit_text(value: object) -> None:
    if not isinstance(value, str) or not value.isdigit():
        raise SourceError("klines limit rejected")
    limit = int(value)
    if not 1 <= limit <= PAGE_LIMIT:
        raise SourceError("klines limit rejected")


def _require_optional_time(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value.isdigit():
        raise SourceError("klines time rejected")
