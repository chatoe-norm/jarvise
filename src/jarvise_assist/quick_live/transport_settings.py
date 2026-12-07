"""Quick transport settings. Registry defaults, then overrides.

A missing or garbled override uses the registry default. An in-range pair that
breaks the write-timeout or dispatch invariant is refused, the same way the
lease invariant is refused. No network.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from jarvise_assist.quick_live.settings_inert import (
    inert_default,
    inert_int,
    parse_reject_codes,
    parse_stored_inert,
)

# Milliseconds in one second. Unit conversion, not a policy threshold.
_MS_PER_S = 1000

_INT_KEYS = (
    "quick_recv_window_ms",
    "quick_write_recv_window_ms",
    "quick_time_sync_min",
    "quick_max_clock_skew_ms",
    "quick_http_timeout_s",
    "quick_write_timeout_s",
    "quick_probe_limit_dev_pct",
    "quick_ratelimit_refresh_min",
    "quick_dispatch_valid_ms",
    "quick_protect_stale_exinfo_max_min",
    "quick_protect_stale_clock_max_min",
    "quick_protect_stale_alert_min",
    "quick_exchange_info_fail_backoff_s",
)

_TRANSPORT_INVARIANT = (
    "transport invariant: quick_write_timeout_s must be at most "
    "quick_write_recv_window_ms/1000, quick_dispatch_valid_ms must be "
    "at least quick_write_recv_window_ms, and "
    "quick_protect_stale_clock_max_min must be at least quick_time_sync_min"
)


@dataclass(frozen=True)
class TransportSettings:
    """Resolved transport numbers. Defaults come from the inert registry."""

    recv_window_ms: int
    write_recv_window_ms: int
    time_sync_min: int
    max_clock_skew_ms: int
    http_timeout_s: int
    write_timeout_s: int
    probe_limit_dev_pct: int
    ratelimit_refresh_min: int
    dispatch_valid_ms: int
    protect_stale_exinfo_max_min: int
    protect_stale_clock_max_min: int
    protect_stale_alert_min: int
    exchange_info_fail_backoff_s: int
    reject_codes: tuple[int, ...]


def _strict_int(key: str, overrides: Mapping[str, str]) -> int:
    if key not in overrides:
        return inert_int(key)
    parsed = parse_stored_inert(key, overrides[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _strict_codes(overrides: Mapping[str, str]) -> tuple[int, ...]:
    key = "quick_reject_codes"
    if key not in overrides:
        return parse_reject_codes(inert_default(key))
    parsed = parse_stored_inert(key, overrides[key])
    return parse_reject_codes(parsed)


def require_transport_invariant(settings: TransportSettings) -> TransportSettings:
    """Return ``settings`` or raise when a transport pair cannot be used together."""
    if settings.write_timeout_s * _MS_PER_S > settings.write_recv_window_ms:
        raise ValueError(_TRANSPORT_INVARIANT)
    if settings.dispatch_valid_ms < settings.write_recv_window_ms:
        raise ValueError(_TRANSPORT_INVARIANT)
    if settings.protect_stale_clock_max_min < settings.time_sync_min:
        raise ValueError(_TRANSPORT_INVARIANT)
    return settings


def build_transport_settings(overrides: Mapping[str, str] | None = None) -> TransportSettings:
    """Registry defaults merged with override text. Bad text for a present key raises."""
    raw = overrides or {}
    settings = TransportSettings(
        recv_window_ms=_strict_int("quick_recv_window_ms", raw),
        write_recv_window_ms=_strict_int("quick_write_recv_window_ms", raw),
        time_sync_min=_strict_int("quick_time_sync_min", raw),
        max_clock_skew_ms=_strict_int("quick_max_clock_skew_ms", raw),
        http_timeout_s=_strict_int("quick_http_timeout_s", raw),
        write_timeout_s=_strict_int("quick_write_timeout_s", raw),
        probe_limit_dev_pct=_strict_int("quick_probe_limit_dev_pct", raw),
        ratelimit_refresh_min=_strict_int("quick_ratelimit_refresh_min", raw),
        dispatch_valid_ms=_strict_int("quick_dispatch_valid_ms", raw),
        protect_stale_exinfo_max_min=_strict_int("quick_protect_stale_exinfo_max_min", raw),
        protect_stale_clock_max_min=_strict_int("quick_protect_stale_clock_max_min", raw),
        protect_stale_alert_min=_strict_int("quick_protect_stale_alert_min", raw),
        exchange_info_fail_backoff_s=_strict_int("quick_exchange_info_fail_backoff_s", raw),
        reject_codes=_strict_codes(raw),
    )
    return require_transport_invariant(settings)


def _stored_rows(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None:
        return {}
    try:
        rows = conn.execute("SELECT key, value FROM assist_quick_inert_setting").fetchall()
    except sqlite3.Error:
        return {}
    found: dict[str, str] = {}
    for row in rows:
        found[str(row["key"])] = str(row["value"])
    return found


def _lenient(overrides: Mapping[str, str]) -> dict[str, str]:
    """Drop transport keys whose stored text is missing or will not parse."""
    kept: dict[str, str] = {}
    for key in _INT_KEYS:
        if key not in overrides:
            continue
        try:
            parse_stored_inert(key, overrides[key])
        except (ValueError, KeyError):
            continue
        kept[key] = overrides[key]
    key = "quick_reject_codes"
    if key in overrides:
        try:
            parse_stored_inert(key, overrides[key])
        except (ValueError, KeyError):
            return kept
        kept[key] = overrides[key]
    return kept


def resolve_transport_settings(conn: sqlite3.Connection | None = None) -> TransportSettings:
    """Defaults, with a garbled override replaced by its default before the invariant.

    A stored pair that parses and still breaks the invariant raises. It is not
    silently widened.
    """
    return build_transport_settings(_lenient(_stored_rows(conn)))
