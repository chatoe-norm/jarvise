"""Adjustable limits for Hermes external context.

Numeric knobs fall back to their defaults when the env value is blank or
invalid. A warning names the env var, a reason code, and the fallback. It
does not include the rejected text. Bounds are validation limits: a value
outside the range falls back, so a safety cap cannot be loosened by a typo.

Night clocks read ``HERMES_NIGHT_*``, the same env names as the trader
catalog, including the enabled switch. This module does not import
``jarvise_trader``. The context MCP loads it and must not import the trader.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

# Fixed n8n morning batch. Not a setting; the trader catalog uses the same clock.
_MORNING_BATCH = "08:20"
_MORNING_BATCH_MINUTES = int(_MORNING_BATCH[:2]) * 60 + int(_MORNING_BATCH[3:])
_MINUTES_PER_DAY = 24 * 60

NIGHT_HOLD_ENABLED_ENV = "HERMES_NIGHT_HOLD_ENABLED"
NIGHT_START_ENV = "HERMES_NIGHT_START"
NIGHT_END_ENV = "HERMES_NIGHT_END"
NIGHT_HOLD_MAX_MINUTES_ENV = "HERMES_NIGHT_HOLD_MAX_MINUTES"
NIGHT_START_DEFAULT = "23:30"
NIGHT_END_DEFAULT = "07:30"
NIGHT_HOLD_ENABLED_DEFAULT = False
NIGHT_HOLD_MAX_MINUTES_DEFAULT = 720
NIGHT_HOLD_MAX_MINUTES_MIN = 60
NIGHT_HOLD_MAX_MINUTES_MAX = 1439

HTTP_TIMEOUT_S_ENV = "JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S"
HTTP_DEADLINE_S_ENV = "JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S"
DEADLINE_EPSILON_S_ENV = "JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S"
WATCHDOG_POLL_S_ENV = "JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S"
DNS_MAX_WORKERS_ENV = "JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS"
MAX_BODY_BYTES_ENV = "JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES"
MACRO_STALE_AFTER_MS_ENV = "JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS"
FUTURE_SKEW_MS_ENV = "JARVISE_HERMES_EXTERNAL_FUTURE_SKEW_MS"
MIN_OBSERVATION_YEAR_ENV = "JARVISE_HERMES_EXTERNAL_MIN_OBSERVATION_YEAR"
SESSION_STALE_AFTER_MS_ENV = "JARVISE_HERMES_EXTERNAL_SESSION_STALE_AFTER_MS"
ASIA_HOURS_ENV = "JARVISE_HERMES_SESSION_ASIA_HOURS"
LONDON_HOURS_ENV = "JARVISE_HERMES_SESSION_LONDON_HOURS"
NEW_YORK_HOURS_ENV = "JARVISE_HERMES_SESSION_NEW_YORK_HOURS"

HTTP_TIMEOUT_S_DEFAULT = 12.0
HTTP_DEADLINE_S_DEFAULT = 12.0
DEADLINE_EPSILON_S_DEFAULT = 0.25
WATCHDOG_POLL_S_DEFAULT = 0.05
DNS_MAX_WORKERS_DEFAULT = 4
MAX_BODY_BYTES_DEFAULT = 256 * 1024
MACRO_STALE_AFTER_MS_DEFAULT = 48 * 60 * 60 * 1000
FUTURE_SKEW_MS_DEFAULT = 300_000
MIN_OBSERVATION_YEAR_DEFAULT = 1970
SESSION_STALE_AFTER_MS_DEFAULT = 24 * 60 * 60 * 1000
ASIA_HOURS_DEFAULT = "08:00-17:00"
LONDON_HOURS_DEFAULT = "14:00-23:00"
NEW_YORK_HOURS_DEFAULT = "20:00-04:00"

_TRUE = frozenset({"1", "true", "yes", "t"})
_FALSE = frozenset({"0", "false", "no", "f"})
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_HOURS_RE = re.compile(r"((?:[01][0-9]|2[0-3]):[0-5][0-9])[-–]((?:[01][0-9]|2[0-3]):[0-5][0-9])")
_INT_TEXT = re.compile(r"[0-9]+")
_FLOAT_TEXT = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_EN_DASH = "\u2013"


@dataclass(frozen=True)
class _NumberSpec:
    env: str
    default: int | float
    kind: str
    low: int | float
    high: int | float
    where: str


_NUMBERS: tuple[_NumberSpec, ...] = (
    _NumberSpec(HTTP_TIMEOUT_S_ENV, HTTP_TIMEOUT_S_DEFAULT, "float", 1.0, 60.0, "jobs"),
    _NumberSpec(HTTP_DEADLINE_S_ENV, HTTP_DEADLINE_S_DEFAULT, "float", 1.0, 60.0, "jobs"),
    _NumberSpec(DEADLINE_EPSILON_S_ENV, DEADLINE_EPSILON_S_DEFAULT, "float", 0.01, 2.0, "jobs"),
    _NumberSpec(WATCHDOG_POLL_S_ENV, WATCHDOG_POLL_S_DEFAULT, "float", 0.01, 1.0, "jobs"),
    _NumberSpec(DNS_MAX_WORKERS_ENV, DNS_MAX_WORKERS_DEFAULT, "int", 1, 32, "jobs"),
    _NumberSpec(MAX_BODY_BYTES_ENV, MAX_BODY_BYTES_DEFAULT, "int", 1024, 1_048_576, "jobs"),
    _NumberSpec(
        MACRO_STALE_AFTER_MS_ENV,
        MACRO_STALE_AFTER_MS_DEFAULT,
        "int",
        60_000,
        14 * 24 * 60 * 60 * 1000,
        "both",
    ),
    _NumberSpec(FUTURE_SKEW_MS_ENV, FUTURE_SKEW_MS_DEFAULT, "int", 0, 24 * 60 * 60 * 1000, "both"),
    _NumberSpec(
        MIN_OBSERVATION_YEAR_ENV,
        MIN_OBSERVATION_YEAR_DEFAULT,
        "int",
        1970,
        2100,
        "both",
    ),
    _NumberSpec(
        SESSION_STALE_AFTER_MS_ENV,
        SESSION_STALE_AFTER_MS_DEFAULT,
        "int",
        60_000,
        7 * 24 * 60 * 60 * 1000,
        "context",
    ),
)

_HOURS: tuple[tuple[str, str], ...] = (
    (ASIA_HOURS_ENV, ASIA_HOURS_DEFAULT),
    (LONDON_HOURS_ENV, LONDON_HOURS_DEFAULT),
    (NEW_YORK_HOURS_ENV, NEW_YORK_HOURS_DEFAULT),
)


@dataclass(frozen=True)
class ExternalSettings:
    http_timeout_s: float
    http_deadline_s: float
    deadline_epsilon_s: float
    watchdog_poll_s: float
    dns_max_workers: int
    max_body_bytes: int
    macro_stale_after_ms: int
    future_skew_ms: int
    min_observation_year: int
    session_stale_after_ms: int
    night_hold_enabled: bool
    night_start: str
    night_end: str
    asia_hours: str
    london_hours: str
    new_york_hours: str


def year_start_ms(year: int) -> int:
    """UTC milliseconds at the start of ``year``. An unusable year is the epoch."""
    try:
        return int(datetime(int(year), 1, 1, tzinfo=UTC).timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return 0


def observation_stale(as_of_ms: int | None, threshold_ms: int, *, now_ms: int) -> bool:
    """True when the provider time is missing, out of range, or older than ``threshold_ms``.

    Fetch time is not a substitute. A missing provider timestamp is stale.
    A time before the minimum observation year, or further ahead than the
    future-skew allowance, is stale as well.
    """
    if as_of_ms is None or threshold_ms < 0:
        return True
    try:
        as_of = int(as_of_ms)
    except (TypeError, ValueError, OverflowError):
        return True
    settings = load_external_settings()
    if as_of < year_start_ms(settings.min_observation_year):
        return True
    try:
        if as_of > now_ms + settings.future_skew_ms:
            return True
    except OverflowError:
        return True
    try:
        return now_ms - as_of > threshold_ms
    except OverflowError:
        return True


def accepted_observation_ms(ms: int, *, now_ms: int) -> int | None:
    """Keep a parsed provider time that sits inside the year and future-skew window.

    Times before the window or beyond the skew are dropped. An old time inside
    the window is kept so the caller can mark it stale from its age.
    """
    try:
        value = int(ms)
    except (TypeError, ValueError, OverflowError):
        return None
    settings = load_external_settings()
    if value < year_start_ms(settings.min_observation_year):
        return None
    try:
        if value > now_ms + settings.future_skew_ms:
            return None
    except OverflowError:
        return None
    return value


def load_external_settings(env: Mapping[str, str] | None = None) -> ExternalSettings:
    """Read external-context settings. ``env is None`` uses the process environment."""
    source: Mapping[str, str] = os.environ if env is None else env
    numbers = {spec.env: _number(spec, source) for spec in _NUMBERS}
    enabled, start, end = _night_window(source)
    hours = {name: _hours(name, default, source) for name, default in _HOURS}
    return ExternalSettings(
        http_timeout_s=float(numbers[HTTP_TIMEOUT_S_ENV]),
        http_deadline_s=float(numbers[HTTP_DEADLINE_S_ENV]),
        deadline_epsilon_s=float(numbers[DEADLINE_EPSILON_S_ENV]),
        watchdog_poll_s=float(numbers[WATCHDOG_POLL_S_ENV]),
        dns_max_workers=int(numbers[DNS_MAX_WORKERS_ENV]),
        max_body_bytes=int(numbers[MAX_BODY_BYTES_ENV]),
        macro_stale_after_ms=int(numbers[MACRO_STALE_AFTER_MS_ENV]),
        future_skew_ms=int(numbers[FUTURE_SKEW_MS_ENV]),
        min_observation_year=int(numbers[MIN_OBSERVATION_YEAR_ENV]),
        session_stale_after_ms=int(numbers[SESSION_STALE_AFTER_MS_ENV]),
        night_hold_enabled=enabled,
        night_start=start,
        night_end=end,
        asia_hours=hours[ASIA_HOURS_ENV],
        london_hours=hours[LONDON_HOURS_ENV],
        new_york_hours=hours[NEW_YORK_HOURS_ENV],
    )


def jobs_compose_defaults() -> tuple[tuple[str, str], ...]:
    """``(env, compose default token)`` the jobs service must forward."""
    return tuple(
        (spec.env, _compose_token(spec.default)) for spec in _NUMBERS if spec.where in {"jobs", "both"}
    )


def context_mcp_compose_defaults() -> tuple[tuple[str, str], ...]:
    """``(env, compose default token)`` the context MCP must forward for the read-time clock."""
    rows: list[tuple[str, str]] = [
        (NIGHT_HOLD_ENABLED_ENV, ""),
        (NIGHT_START_ENV, ""),
        (NIGHT_END_ENV, ""),
        (NIGHT_HOLD_MAX_MINUTES_ENV, ""),
    ]
    rows.extend(_HOURS)
    rows.extend(
        (spec.env, _compose_token(spec.default)) for spec in _NUMBERS if spec.where in {"context", "both"}
    )
    return tuple(rows)


def _compose_token(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _lookup(source: Mapping[str, str], env: str) -> str | None:
    if env not in source:
        return None
    text = source.get(env)
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped == "":
        return None
    return stripped


def _warn(env: str, reason: str, fallback: object) -> None:
    logger.warning(
        "hermes external setting key=%s reason=%s fallback=%s",
        env,
        reason,
        fallback,
    )


def _number(spec: _NumberSpec, source: Mapping[str, str]) -> int | float:
    text = _lookup(source, spec.env)
    if text is None:
        return spec.default
    if spec.kind == "int":
        if _INT_TEXT.fullmatch(text) is None:
            _warn(spec.env, "bad_int", _compose_token(spec.default))
            return spec.default
        try:
            value: int | float = int(text)
        except (ValueError, OverflowError):
            _warn(spec.env, "bad_int", _compose_token(spec.default))
            return spec.default
    else:
        if _FLOAT_TEXT.fullmatch(text) is None:
            _warn(spec.env, "bad_float", _compose_token(spec.default))
            return spec.default
        try:
            value = float(text)
        except (ValueError, OverflowError):
            _warn(spec.env, "bad_float", _compose_token(spec.default))
            return spec.default
    if value < spec.low or value > spec.high:
        _warn(spec.env, "out_of_range", _compose_token(spec.default))
        return spec.default
    return value


def _hours(env: str, default: str, source: Mapping[str, str]) -> str:
    text = _lookup(source, env)
    if text is None:
        return _display_hours(default)
    if _HOURS_RE.fullmatch(text) is None:
        _warn(env, "bad_hours", _display_hours(default))
        return _display_hours(default)
    return _display_hours(text)


def _display_hours(text: str) -> str:
    match = _HOURS_RE.fullmatch(text.strip())
    if match is None:
        return text
    return f"{match.group(1)}{_EN_DASH}{match.group(2)}"


def _clock_minutes(value: str) -> int | None:
    if _CLOCK.fullmatch(value) is None:
        return None
    hour_text, minute_text = value.split(":", 1)
    return int(hour_text) * 60 + int(minute_text)


def _night_duration(start: int, end: int) -> int:
    if start > end:
        return (_MINUTES_PER_DAY - start) + end
    return end - start


def _night_window(source: Mapping[str, str]) -> tuple[bool, str, str]:
    enabled = _bool_setting(NIGHT_HOLD_ENABLED_ENV, NIGHT_HOLD_ENABLED_DEFAULT, source)
    start = _clock_setting(NIGHT_START_ENV, NIGHT_START_DEFAULT, source)
    end = _clock_setting(NIGHT_END_ENV, NIGHT_END_DEFAULT, source)
    maximum = _max_minutes(source)
    start, end = _enforce_night_window(start, end, maximum)
    return enabled, start, end


def _bool_setting(env: str, default: bool, source: Mapping[str, str]) -> bool:
    text = _lookup(source, env)
    if text is None:
        return default
    token = text.lower()
    if token in _TRUE:
        return True
    if token in _FALSE:
        return False
    _warn(env, "bad_bool", default)
    return default


def _clock_setting(env: str, default: str, source: Mapping[str, str]) -> str:
    text = _lookup(source, env)
    if text is None:
        return default
    if _CLOCK.fullmatch(text) is None:
        _warn(env, "bad_clock", default)
        return default
    return text


def _max_minutes(source: Mapping[str, str]) -> int:
    text = _lookup(source, NIGHT_HOLD_MAX_MINUTES_ENV)
    if text is None:
        return NIGHT_HOLD_MAX_MINUTES_DEFAULT
    if _INT_TEXT.fullmatch(text) is None:
        _warn(NIGHT_HOLD_MAX_MINUTES_ENV, "bad_int", NIGHT_HOLD_MAX_MINUTES_DEFAULT)
        return NIGHT_HOLD_MAX_MINUTES_DEFAULT
    try:
        value = int(text)
    except (ValueError, OverflowError):
        _warn(NIGHT_HOLD_MAX_MINUTES_ENV, "bad_int", NIGHT_HOLD_MAX_MINUTES_DEFAULT)
        return NIGHT_HOLD_MAX_MINUTES_DEFAULT
    if value < NIGHT_HOLD_MAX_MINUTES_MIN or value > NIGHT_HOLD_MAX_MINUTES_MAX:
        _warn(NIGHT_HOLD_MAX_MINUTES_ENV, "out_of_range", NIGHT_HOLD_MAX_MINUTES_DEFAULT)
        return NIGHT_HOLD_MAX_MINUTES_DEFAULT
    return value


def _enforce_night_window(start: str, end: str, maximum: int) -> tuple[str, str]:
    """Reset a window that holds through 08:20 or runs longer than the max.

    Same order as the trader loader: end after the morning batch, a wrap that
    contains 08:20, then duration over the max. The enabled switch is unchanged.
    """
    start_min = _clock_minutes(start)
    end_min = _clock_minutes(end)
    if start_min is None or end_min is None:
        _warn_night("bad_window_state", maximum)
        return NIGHT_START_DEFAULT, NIGHT_END_DEFAULT
    reason: str | None = None
    if end_min > _MORNING_BATCH_MINUTES:
        reason = "end_after_morning_batch"
    elif start_min > end_min and start_min <= _MORNING_BATCH_MINUTES:
        reason = "window_contains_morning_batch"
    elif _night_duration(start_min, end_min) > maximum:
        reason = "window_too_long"
    if reason is None:
        return start, end
    _warn_night(reason, maximum)
    return NIGHT_START_DEFAULT, NIGHT_END_DEFAULT


def _warn_night(reason: str, maximum: int) -> None:
    default_duration = _night_duration(
        _clock_minutes(NIGHT_START_DEFAULT) or 0,
        _clock_minutes(NIGHT_END_DEFAULT) or 0,
    )
    if default_duration > maximum:
        logger.warning(
            "hermes external setting pair=NIGHT_START/NIGHT_END reason=%s fallback=%s,%s max=%s",
            reason,
            NIGHT_START_DEFAULT,
            NIGHT_END_DEFAULT,
            NIGHT_HOLD_MAX_MINUTES_DEFAULT,
        )
        return
    logger.warning(
        "hermes external setting pair=NIGHT_START/NIGHT_END reason=%s fallback=%s,%s",
        reason,
        NIGHT_START_DEFAULT,
        NIGHT_END_DEFAULT,
    )
