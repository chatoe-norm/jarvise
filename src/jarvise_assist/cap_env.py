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
    """Return ``default`` when ``raw`` is missing, blank, or not an int >= 1.

    ``int`` raises ``ValueError`` when a digit string exceeds the interpreter
    conversion limit (including an oversized run of zeros). That case warns
    once and returns ``default``, the same as any other invalid value.
    """
    if raw is None:
        return default
    if not isinstance(raw, str):
        _warn_once(f"{name}:type", "%s is invalid; using default %s", name, default)
        return default
    text = raw.strip()
    if text == "":
        return default
    shown = text[:80]

    def invalid() -> int:
        _warn_once(
            f"{name}:{shown}",
            "%s=%r is invalid; using default %s",
            name,
            shown,
            default,
        )
        return default

    if _DECIMAL_INT.fullmatch(text) is None:
        return invalid()
    try:
        value = int(text)
    except ValueError:
        return invalid()
    if value < 1:
        return invalid()
    return value


def _warn_once(token: str, message: str, *args: object) -> None:
    if token in _WARNED:
        return
    _WARNED.add(token)
    logger.warning(message, *args)
