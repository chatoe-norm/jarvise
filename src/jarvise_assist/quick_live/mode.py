"""Parse a Quick execute mode string. Not wired into any existing path."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_MODES = frozenset({"off", "dryrun", "testnet", "live"})
# One warning per process for each of the two noisy cases (unknown, legacy on).
_LOGGED: set[str] = set()


def _warn_once(kind: str, message: str) -> None:
    if kind in _LOGGED:
        return
    _LOGGED.add(kind)
    logger.warning(message)


def parse_quick_execute_mode(raw: str, assist_mode: str) -> str:
    """Trim and lowercase ``raw``.

    ``off|dryrun|testnet|live`` return themselves. Legacy ``on`` follows
    ``assist_mode`` when that is one of the same four values, otherwise ``off``,
    and is logged once per process as deprecated. Empty stays ``off`` with no
    log. Any other value is ``off`` and is logged once per process.
    """
    value = (raw or "").strip().lower()
    if value in _MODES:
        return value
    if value == "on":
        _warn_once(
            "legacy-on",
            "JARVISE_QUICK_EXECUTE=on is deprecated; following assist execute mode",
        )
        followed = (assist_mode or "").strip().lower()
        if followed in _MODES:
            return followed
        return "off"
    if value == "":
        return "off"
    _warn_once("unknown", "JARVISE_QUICK_EXECUTE value is unknown; using off")
    return "off"
