"""Load the Hermes trader settings catalog.

``load_trader_settings(None)`` and ``load_trader_settings({})`` return catalog
defaults and do not read the process environment. Pass an explicit mapping to
override. Unknown mapping keys are ignored. Invalid values (non-finite,
out of range, bad enum, empty list items, or a min/max pair in the wrong
order) fall back to that key's default and log a warning. Parsing does not
raise. A warning names the key, the reason, and the fallback, and it does
not include the rejected text. A night window that ends after 08:20, contains
08:20, or exceeds ``NIGHT_HOLD_MAX_MINUTES`` resets both clocks to their defaults.
Importing this package does not log and does not change process behavior.

Each key has its own env name. Names use the ``HERMES_`` prefix unless the
key already starts with ``HERMES_`` or the plan names the env directly
(``JARVISE_ASSIST_MAX_OPEN_IDEAS``, ``LLM_BUDGET_CAP_USD_MO``,
``LLM_BUDGET_ALERT_USD_MO``). This loader never reads live, execute, assist,
or analyze flags, and it never reads ``BINANCE_API_KEY``. A catalog
value marked secret is stored for its caller and redacted in the info log.

| kind | min / max mean |
| --- | --- |
| int, float | inclusive numeric bounds, unless ``exclusive_minimum`` |
| enum | allowed tokens; min and max are empty |
| clock | ``00:00`` .. ``23:59`` |
| model, token, hostport | length bounds; hostport also requires port 1..65535 |
| csv_* | item count; numeric csv kinds also have per-item bounds |
| path | an absolute path with no ``..`` segment |
| symbol_rate_map | ``SYMBOL=rate`` pairs; each rate is above 0 and at most 0.1 |
"""

from __future__ import annotations

import logging
import math
import posixpath
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from jarvise_trader.catalog import SettingSpec, settings_catalog

logger = logging.getLogger(__name__)

# Fixed n8n cron `20 8 * * *`; not a setting; change only together with the cron.
MORNING_BATCH_CLOCK = "08:20"
_MINUTES_PER_DAY = 1440

# Low value must be <= high value after parsing. A violation resets both keys.
ORDERED_PAIRS: tuple[tuple[str, str], ...] = (
    ("RISK_SCALE_MIN", "RISK_SCALE_MAX"),
    ("ZRAM_MIN_GIB", "ZRAM_MAX_GIB"),
    ("VM_SWAPPINESS_MIN", "VM_SWAPPINESS_MAX"),
    ("RAM_TYPICAL_MIN_GIB", "RAM_TYPICAL_MAX_GIB"),
    ("CONF_MIN", "CONF_MAX"),
    ("CONF_RSI_LONG_LO", "CONF_RSI_LONG_HI"),
    ("CONF_RSI_SHORT_LO", "CONF_RSI_SHORT_HI"),
    ("BASE_SIZE_PCT", "MAX_SIZE_PCT"),
    ("EMA_FAST", "EMA_MID"),
    ("EMA_MID", "EMA_SLOW"),
    ("ADX_RANGE", "ADX_TREND"),
    ("LLM_BUDGET_ALERT_USD_MO", "LLM_BUDGET_CAP_USD_MO"),
    ("STOP_BUFFER_ATR1H", "MAX_STOP_ATR1H"),
    # Plan §1.8: precheck drift must not be wider than the later max-move check.
    ("REVIEW_PRECHECK_DRIFT_R", "REVIEW_MAX_MOVE_R"),
    ("LEARNINGYARD_RESERVE_MIN_MIB", "LEARNINGYARD_RESERVE_MIB"),
    ("COIN_TREND_ADX_SKIP_BELOW", "COIN_TREND_ADX_TREND_MIN"),
    ("REVIEWER_MID_RANGE_PCT_LOW", "REVIEWER_MID_RANGE_PCT_HIGH"),
)

_TRUE = {"1", "true", "yes", "t"}
_FALSE = {"0", "false", "no", "f"}
_INT_TEXT = re.compile(r"[+-]?[0-9]+")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
_HOST = re.compile(r"[a-z0-9.-]+")


class _Bad:
    def __init__(self, reason: str) -> None:
        self.reason = reason


@dataclass(frozen=True, slots=True, repr=False)
class TraderSettings:
    """Immutable snapshot. Attribute names match section 6 keys."""

    _values: Mapping[str, object]

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return object.__getattribute__(self, "_values")[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __getitem__(self, key: str) -> object:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._values


def _display(spec: SettingSpec, value: object) -> str:
    """Format one catalog value. A set secret is never written in cleartext."""
    if spec.secret and value not in ("", None):
        return "<redacted>"
    return _fmt(value)


def _fmt(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, tuple):
        if not value:
            return "-"
        return ",".join(_fmt(item) for item in value)
    return str(value)


def _parts(text: str) -> list[str] | _Bad:
    parts = [part.strip() for part in text.split(",")]
    if not parts or any(part == "" for part in parts):
        return _Bad("bad_csv")
    return parts


def _finish_csv(values: Sequence[object], spec: SettingSpec) -> tuple[object, ...] | _Bad:
    if len(values) != len(set(values)):
        return _Bad("duplicate")
    low = spec.minimum
    high = spec.maximum
    if not isinstance(low, int) or not isinstance(high, int) or not low <= len(values) <= high:
        return _Bad("bad_csv")
    return tuple(values)


def _numeric_bounds(spec: SettingSpec) -> tuple[int | float, int | float]:
    if spec.kind.startswith("csv_"):
        low: object = spec.item_min
        high: object = spec.item_max
    else:
        low = spec.minimum
        high = spec.maximum
    if (
        isinstance(low, bool)
        or isinstance(high, bool)
        or not isinstance(low, (int, float))
        or not isinstance(high, (int, float))
    ):
        raise TypeError(f"{spec.key} is missing numeric bounds")
    return low, high


def _convert_int(text: str) -> int | None:
    """Parse an ASCII integer. None when the digit string cannot be converted."""
    try:
        return int(text)
    except (ValueError, OverflowError):
        return None


def _parse_number(text: str, spec: SettingSpec, *, as_int: bool) -> object:
    if as_int:
        if _INT_TEXT.fullmatch(text) is None:
            return _Bad("bad_int")
        parsed = _convert_int(text)
        if parsed is None:
            return _Bad("bad_int")
        value: int | float = parsed
    else:
        if re.search(r"nan|inf", text, flags=re.IGNORECASE):
            return _Bad("non_finite")
        try:
            value = float(text)
        except (ValueError, OverflowError):
            return _Bad("bad_float")
        if not math.isfinite(value):
            return _Bad("non_finite")
    low, high = _numeric_bounds(spec)
    if value < low or value > high:
        return _Bad("out_of_range")
    if spec.exclusive_minimum and value <= low:
        return _Bad("out_of_range")
    return value


def _parse_csv_numbers(text: str, spec: SettingSpec, *, as_int: bool) -> object:
    parts = _parts(text)
    if isinstance(parts, _Bad):
        return parts
    values: list[object] = []
    for part in parts:
        parsed = _parse_number(part, spec, as_int=as_int)
        if isinstance(parsed, _Bad):
            return parsed
        values.append(parsed)
    return _finish_csv(values, spec)


def _parse(spec: SettingSpec, text: str) -> object:
    if spec.kind == "bool":
        token = text.lower()
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
        return _Bad("bad_bool")
    if spec.kind == "int":
        return _parse_number(text, spec, as_int=True)
    if spec.kind == "float":
        return _parse_number(text, spec, as_int=False)
    if spec.kind == "enum":
        if spec.allowed is None or text not in spec.allowed:
            return _Bad("bad_enum")
        return text
    if spec.kind == "clock":
        if _CLOCK.fullmatch(text) is None:
            return _Bad("bad_clock")
        return text
    if spec.kind == "model":
        if _MODEL.fullmatch(text) is None:
            return _Bad("bad_token")
        return text
    if spec.kind == "token":
        if spec.pattern is None or re.fullmatch(spec.pattern, text) is None:
            return _Bad("bad_token")
        return text
    if spec.kind == "hostport":
        host, separator, port_text = text.rpartition(":")
        # ASCII digits only. ``isdigit`` rejects a leading sign that ``_INT_TEXT`` allows.
        if (
            separator == ""
            or _HOST.fullmatch(host) is None
            or _INT_TEXT.fullmatch(port_text) is None
            or not port_text.isdigit()
        ):
            return _Bad("bad_token")
        port = _convert_int(port_text)
        if port is None or not 1 <= port <= 65535:
            return _Bad("bad_token" if port is None else "out_of_range")
        low = spec.minimum
        high = spec.maximum
        if isinstance(low, int) and isinstance(high, int) and not low <= len(text) <= high:
            return _Bad("bad_token")
        return text
    if spec.kind in {"csv_int", "csv_float"}:
        return _parse_csv_numbers(text, spec, as_int=spec.kind == "csv_int")
    if spec.kind == "csv_str":
        parts = _parts(text)
        if isinstance(parts, _Bad):
            return parts
        if spec.allowed is None or any(part not in spec.allowed for part in parts):
            return _Bad("bad_enum")
        return _finish_csv(parts, spec)
    if spec.kind == "csv_symbol":
        parts = _parts(text)
        if isinstance(parts, _Bad):
            return parts
        if any(re.fullmatch(r"[A-Z0-9]{2,20}", part) is None for part in parts):
            return _Bad("bad_csv")
        return _finish_csv(parts, spec)
    if spec.kind == "path":
        return _parse_path(text)
    if spec.kind == "symbol_rate_map":
        return _parse_rate_map(text, spec)
    return _Bad("bad_token")


def _parse_path(text: str) -> str | _Bad:
    """Accept one absolute path. Relative paths and ``..`` fall back."""
    if "\x00" in text or not text.startswith("/") or text.endswith("/"):
        return _Bad("bad_path")
    if text != posixpath.normpath(text) or ".." in text.split("/"):
        return _Bad("bad_path")
    return text


def _parse_rate_map(text: str, spec: SettingSpec) -> tuple[tuple[str, float], ...] | _Bad:
    """Parse ``BTCUSDT=0.0125,ETHUSDT=0.02``. Each rate is above 0 and at most 0.1."""
    parts = _parts(text)
    if isinstance(parts, _Bad):
        return parts
    rows: list[tuple[str, float]] = []
    seen: set[str] = set()
    for part in parts:
        symbol, separator, raw = part.partition("=")
        if separator == "" or re.fullmatch(r"[A-Z0-9]{2,20}", symbol) is None:
            return _Bad("bad_csv")
        if symbol in seen:
            return _Bad("duplicate")
        if re.search(r"nan|inf", raw, flags=re.IGNORECASE):
            return _Bad("non_finite")
        try:
            rate = float(raw)
        except (ValueError, OverflowError):
            return _Bad("bad_float")
        if not math.isfinite(rate):
            return _Bad("non_finite")
        low = spec.item_min
        high = spec.item_max
        if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
            return _Bad("bad_csv")
        if rate <= low or rate > high:
            return _Bad("out_of_range")
        seen.add(symbol)
        rows.append((symbol, rate))
    finished = _finish_csv(rows, spec)
    if isinstance(finished, _Bad):
        return finished
    return tuple(rows)


def _log_catalog(resolved: Mapping[str, object]) -> None:
    for spec in settings_catalog():
        logger.info(
            "hermes setting key=%s value=%s default=%s min=%s max=%s unit=%s env=%s",
            spec.key,
            _display(spec, resolved[spec.key]),
            _display(spec, spec.default),
            _fmt(spec.minimum),
            _fmt(spec.maximum),
            spec.unit,
            spec.env,
        )


def _enforce_pairs(resolved: dict[str, object], by_key: Mapping[str, SettingSpec]) -> None:
    """Reset violating pairs until every ordered pair holds.

    Resetting one pair can break an earlier pair in the same chain
    (``EMA_FAST`` 100, ``EMA_MID`` 150, ``EMA_SLOW`` 25). Repeat so the
    snapshot cannot keep that new violation.

    The repeat is capped at ``len(ORDERED_PAIRS) + 2``. That is enough for
    the longest chain, a clean confirmation pass, and one spare. A reset
    that keeps recreating a violation must not spin. Hitting the cap writes
    every ordered-pair key back to its catalog default and returns.
    """
    # One forced group reset beats another unbounded pass over a stuck pair.
    for _pass in range(len(ORDERED_PAIRS) + 2):
        changed = False
        for low_key, high_key in ORDERED_PAIRS:
            low = resolved[low_key]
            high = resolved[high_key]
            if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low > high:
                logger.warning(
                    "hermes setting pair=%s/%s reason=min_gt_max fallback=%s,%s",
                    low_key,
                    high_key,
                    _fmt(by_key[low_key].default),
                    _fmt(by_key[high_key].default),
                )
                resolved[low_key] = by_key[low_key].default
                resolved[high_key] = by_key[high_key].default
                changed = True
        if not changed:
            return
    logger.warning("hermes setting pair=group reason=pair_cap fallback=defaults")
    for low_key, high_key in ORDERED_PAIRS:
        resolved[low_key] = by_key[low_key].default
        resolved[high_key] = by_key[high_key].default


def _clock_minutes(value: object) -> int | None:
    if not isinstance(value, str) or _CLOCK.fullmatch(value) is None:
        return None
    hour_text, minute_text = value.split(":", 1)
    return int(hour_text) * 60 + int(minute_text)


def _night_duration(start: int, end: int) -> int:
    """Minutes in the window. ``start == end`` is empty. A wrap counts across midnight."""
    if start > end:
        return (_MINUTES_PER_DAY - start) + end
    return end - start


def _reset_night_clocks(
    resolved: dict[str, object],
    by_key: Mapping[str, SettingSpec],
    *,
    reason: str,
    maximum: int | None,
) -> None:
    """Put both clocks back. Reset the max when the default window would still exceed it."""
    start_default = by_key["NIGHT_START"].default
    end_default = by_key["NIGHT_END"].default
    resolved["NIGHT_START"] = start_default
    resolved["NIGHT_END"] = end_default
    default_start = _clock_minutes(start_default)
    default_end = _clock_minutes(end_default)
    default_duration = (
        _night_duration(default_start, default_end)
        if default_start is not None and default_end is not None
        else _MINUTES_PER_DAY
    )
    if maximum is not None and default_duration > maximum:
        max_default = by_key["NIGHT_HOLD_MAX_MINUTES"].default
        resolved["NIGHT_HOLD_MAX_MINUTES"] = max_default
        logger.warning(
            "hermes setting pair=NIGHT_START/NIGHT_END reason=%s fallback=%s,%s max=%s",
            reason,
            _fmt(start_default),
            _fmt(end_default),
            _fmt(max_default),
        )
        return
    logger.warning(
        "hermes setting pair=NIGHT_START/NIGHT_END reason=%s fallback=%s,%s",
        reason,
        _fmt(start_default),
        _fmt(end_default),
    )


def _enforce_night_window(resolved: dict[str, object], by_key: Mapping[str, SettingSpec]) -> None:
    """Reset a night window that would hold through 08:20 or run longer than the max.

    Checked once, after per-key fallback, in order: end after the morning batch,
    wrap that contains 08:20, then duration over the max. The first violation is
    the warning reason. ``NIGHT_HOLD_ENABLED`` is left as resolved. One warning,
    with no rejected text.
    """
    start = _clock_minutes(resolved.get("NIGHT_START"))
    end = _clock_minutes(resolved.get("NIGHT_END"))
    batch = _clock_minutes(MORNING_BATCH_CLOCK)
    maximum = resolved.get("NIGHT_HOLD_MAX_MINUTES")
    if (
        start is None
        or end is None
        or batch is None
        or isinstance(maximum, bool)
        or not isinstance(maximum, int)
    ):
        _reset_night_clocks(resolved, by_key, reason="bad_window_state", maximum=None)
        return
    reason: str | None = None
    if end > batch:
        reason = "end_after_morning_batch"
    elif start > end and start <= batch:
        reason = "window_contains_morning_batch"
    elif _night_duration(start, end) > maximum:
        reason = "window_too_long"
    if reason is None:
        return
    _reset_night_clocks(resolved, by_key, reason=reason, maximum=maximum)


def load_trader_settings(env: Mapping[str, str] | None = None, *, quiet: bool = False) -> TraderSettings:
    """Return a frozen settings snapshot.

    ``env is None`` uses catalog defaults only and does not read the process
    environment. An explicit mapping overrides keys by their catalog env name.
    Unset, blank, and invalid entries keep that key's default.

    ``quiet=True`` skips the per-key info line. Validation warnings still log,
    with the key, the reason, and the fallback, and without the rejected text.
    """
    overrides: Mapping[str, str] = {} if env is None else env
    by_key = {spec.key: spec for spec in settings_catalog()}
    resolved: dict[str, object] = {}
    for spec in settings_catalog():
        if spec.env not in overrides:
            resolved[spec.key] = spec.default
            continue
        raw = overrides[spec.env]
        if not isinstance(raw, str):
            logger.warning(
                "hermes setting key=%s reason=bad_type fallback=%s",
                spec.key,
                _display(spec, spec.default),
            )
            resolved[spec.key] = spec.default
            continue
        text = raw.strip()
        if text == "":
            resolved[spec.key] = spec.default
            continue
        parsed = _parse(spec, text)
        if isinstance(parsed, _Bad):
            logger.warning(
                "hermes setting key=%s reason=%s fallback=%s",
                spec.key,
                parsed.reason,
                _display(spec, spec.default),
            )
            resolved[spec.key] = spec.default
            continue
        resolved[spec.key] = parsed
    _enforce_pairs(resolved, by_key)
    _enforce_night_window(resolved, by_key)
    if not quiet:
        _log_catalog(resolved)
    return TraderSettings(_values=MappingProxyType(resolved))
