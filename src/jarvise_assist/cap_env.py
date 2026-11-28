"""Call-time parse for assist cap env vars.

Blank or unset keeps the code default and does not warn. Any other value that
is not a decimal integer >= 1 falls back to that default and warns once.
There is no upper bound here; a registry that owns the key may still clamp.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_DECIMAL_INT = re.compile(r"^[0-9]+$")
_WARNED: set[str] = set()


def parse_positive_int_setting(name: str, raw: object, *, default: int) -> int:
    """Return ``default`` when ``raw`` is missing, blank, or not an int >= 1."""
    if raw is None:
        return default
    if not isinstance(raw, str):
        _warn_once(f"{name}:type", "%s is invalid; using default %s", name, default)
        return default
    text = raw.strip()
    if text == "":
        return default
    shown = text[:80]
    if _DECIMAL_INT.fullmatch(text) is None or int(text) < 1:
        _warn_once(
            f"{name}:{shown}",
            "%s=%r is invalid; using default %s",
            name,
            shown,
            default,
        )
        return default
    return int(text)


def _warn_once(token: str, message: str, *args: object) -> None:
    if token in _WARNED:
        return
    _WARNED.add(token)
    logger.warning(message, *args)
