"""Int bounds taken from the trader catalog.

Eval code asks here instead of copying a catalog minimum or maximum.
"""

from __future__ import annotations

from jarvise_trader.catalog import SettingSpec, settings_catalog


def catalog_int_bounds(key: str) -> tuple[int, int]:
    """Return ``(minimum, maximum)`` for one int setting."""
    spec = _spec(key)
    if spec.kind != "int" or type(spec.minimum) is not int or type(spec.maximum) is not int:
        raise ValueError("bounds")
    return spec.minimum, spec.maximum


def catalog_default(key: str) -> object:
    """Return the catalog default for one setting. Env overrides are not read."""
    return _spec(key).default


def _spec(key: str) -> SettingSpec:
    for spec in settings_catalog():
        if spec.key == key:
            return spec
    raise ValueError("bounds")
