"""Read numbers from an already loaded ``TraderSettings`` object.

No environment access and no I/O. Callers pass the snapshot from
``load_trader_settings``.
"""

from __future__ import annotations

import math

from jarvise_trader.settings import TraderSettings


def require_settings(settings: object) -> TraderSettings:
    """Return ``settings`` when it is a ``TraderSettings`` snapshot."""
    if not isinstance(settings, TraderSettings):
        raise TypeError("settings_type")
    return settings


def _raw(settings: object, key: str) -> object:
    loaded = require_settings(settings)
    try:
        return loaded[key]
    except KeyError as exc:
        raise ValueError("bad_setting") from exc


def catalog_float(settings: object, key: str) -> float:
    """Return a finite float. Bools are rejected."""
    value = _raw(settings, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("bad_setting")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("bad_setting")
    return number


def catalog_int(settings: object, key: str) -> int:
    """Return an int. Bools and non-integers are rejected."""
    value = _raw(settings, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("bad_setting")
    return value


def catalog_bool(settings: object, key: str) -> bool:
    """Return a bool. Other types are rejected."""
    value = _raw(settings, key)
    if not isinstance(value, bool):
        raise ValueError("bad_setting")
    return value


def catalog_str(settings: object, key: str) -> str:
    """Return a text setting."""
    value = _raw(settings, key)
    if not isinstance(value, str) or value == "":
        raise ValueError("bad_setting")
    return value


def catalog_floats(settings: object, key: str) -> tuple[float, ...]:
    """Return a tuple of finite floats."""
    value = _raw(settings, key)
    if isinstance(value, (str, bytes)) or not isinstance(value, tuple):
        raise ValueError("bad_setting")
    numbers: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("bad_setting")
        number = float(item)
        if not math.isfinite(number):
            raise ValueError("bad_setting")
        numbers.append(number)
    return tuple(numbers)


def catalog_rate_map(settings: object, key: str) -> dict[str, float]:
    """Return symbol to rate. An empty catalog map is an empty dict."""
    value = _raw(settings, key)
    if isinstance(value, (str, bytes)) or not isinstance(value, tuple):
        raise ValueError("bad_setting")
    rates: dict[str, float] = {}
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            raise ValueError("bad_setting")
        symbol, rate = item
        if not isinstance(symbol, str) or symbol == "":
            raise ValueError("bad_setting")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            raise ValueError("bad_setting")
        number = float(rate)
        rates[symbol] = number
    return rates


def catalog_strings(settings: object, key: str) -> tuple[str, ...]:
    """Return a tuple of non-empty strings."""
    value = _raw(settings, key)
    if isinstance(value, (str, bytes)) or not isinstance(value, tuple):
        raise ValueError("bad_setting")
    texts: list[str] = []
    for item in value:
        if not isinstance(item, str) or item == "":
            raise ValueError("bad_setting")
        texts.append(item)
    return tuple(texts)
