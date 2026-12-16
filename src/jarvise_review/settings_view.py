"""Reviewer settings from the trader catalog. Does not read a .env file."""

from __future__ import annotations

import os
from collections.abc import Mapping

from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import TraderSettings, load_trader_settings

_ENV_PREFIXES = ("REVIEWER_", "LLM_BUDGET_")


def load_reviewer_settings(env: Mapping[str, str] | TraderSettings | None = None) -> TraderSettings:
    """Catalog defaults, plus reviewer and LLM-budget overrides when passed in.

    ``None`` reads only those keys from the process environment. Other
    variables, including tokens, are left unread.
    """
    if isinstance(env, TraderSettings):
        return env
    if env is None:
        picked: dict[str, str] = {}
        for spec in settings_catalog():
            if spec.key.startswith(_ENV_PREFIXES) and spec.env in os.environ:
                picked[spec.env] = os.environ[spec.env]
        return load_trader_settings(picked, quiet=True)
    return load_trader_settings(env, quiet=True)


def _raw(settings: TraderSettings | None, key: str) -> object:
    loaded = load_reviewer_settings(None) if settings is None else settings
    return loaded[key]


def review_int(settings: TraderSettings | None, key: str) -> int:
    value = _raw(settings, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(key)
    return value


def review_float(settings: TraderSettings | None, key: str) -> float:
    value = _raw(settings, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(key)
    return float(value)


def review_text(settings: TraderSettings | None, key: str) -> str:
    value = _raw(settings, key)
    if not isinstance(value, str) or value == "":
        raise ValueError(key)
    return value


def review_symbols(settings: TraderSettings | None, key: str) -> tuple[str, ...]:
    value = _raw(settings, key)
    if isinstance(value, (str, bytes)) or not isinstance(value, tuple):
        raise ValueError(key)
    symbols: list[str] = []
    for item in value:
        if not isinstance(item, str) or item == "":
            raise ValueError(key)
        symbols.append(item)
    return tuple(symbols)
