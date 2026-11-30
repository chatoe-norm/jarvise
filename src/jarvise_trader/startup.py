"""Startup check that a trader process has no Binance or bot-token env names.

Only names are inspected. Values are never read, stored, logged, or copied
into a result, an exception, or CLI output. ``check_trader_process_env(None)``
is the only call that reads ``os.environ``. Importing this module does not.

A name fails closed when its ASCII/Unicode uppercase form starts with
``BINANCE_``, equals one of the bot-token names below, or ends with
``_TOKEN_FILE`` (for example ``TELEGRAM_BOT_TOKEN_FILE``). Case-exact
equivalents are the same spellings in any case (``telegram_bot_token``,
``Telegram_Bot_Token``). ``OPENROUTER_API_KEY_AGENTS`` and ``HERMES_*``
settings other than ``HERMES_BOT_TOKEN`` are not failures.

Bot-token names:

- ``TELEGRAM_BOT_TOKEN``
- ``BOT_TOKEN``
- ``TG_BOT_TOKEN``
- ``TELEGRAM_TOKEN``
- ``JARVISE_BOT_TOKEN``
- ``JARVISE_TELEGRAM_TOKEN``
- ``HERMES_BOT_TOKEN``
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

BOT_TOKEN_NAMES = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "BOT_TOKEN",
        "TG_BOT_TOKEN",
        "TELEGRAM_TOKEN",
        "JARVISE_BOT_TOKEN",
        "JARVISE_TELEGRAM_TOKEN",
        "HERMES_BOT_TOKEN",
    }
)


class StartupCheckError(RuntimeError):
    """Raised by ``ensure_trader_process_env`` when a forbidden name is set.

    ``offending_names`` and the message contain names only.
    """

    def __init__(self, offending_names: tuple[str, ...]) -> None:
        self.offending_names = offending_names
        super().__init__("trader startup refused: " + ", ".join(offending_names))


@dataclass(frozen=True, slots=True)
class StartupCheckResult:
    """``ok`` is false when any offending name is present. Names only."""

    ok: bool
    offending_names: tuple[str, ...]


def _offending(name: str) -> bool:
    folded = name.upper()
    return folded.startswith("BINANCE_") or folded in BOT_TOKEN_NAMES or folded.endswith("_TOKEN_FILE")


def check_trader_process_env(env: Mapping[str, str] | None = None) -> StartupCheckResult:
    """Return whether ``env`` is free of Binance and bot-token names.

    ``env is None`` reads process names via ``os.environ`` and does not read
    values. Any other object that is not a mapping is rejected before iteration
    so a list of secrets cannot be reported as names.
    """
    if env is not None and not isinstance(env, Mapping):
        raise TypeError("env must be a mapping")
    source = cast(Mapping[Any, Any], os.environ if env is None else env)
    names: list[str] = []
    for key in source:
        if not isinstance(key, str):
            names.append("<non-string-name>")
            continue
        if _offending(key):
            names.append(key)
    offending = tuple(sorted(set(names)))
    return StartupCheckResult(ok=not offending, offending_names=offending)


def ensure_trader_process_env(env: Mapping[str, str] | None = None) -> StartupCheckResult:
    """Return the check, or raise ``StartupCheckError`` when it is not ok."""
    result = check_trader_process_env(env)
    if not result.ok:
        raise StartupCheckError(result.offending_names)
    return result


def main(env: Mapping[str, str] | None = None) -> int:
    """Print ``ok`` or ``fail`` plus offending names. Return 0 only when ok."""
    result = check_trader_process_env(env)
    if result.ok:
        print("ok")
        return 0
    print("fail")
    for name in result.offending_names:
        print(name)
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
