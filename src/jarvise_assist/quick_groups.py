"""Pure Quick correlation-group helpers. No database and no ``quick_live`` import."""

from __future__ import annotations

import re
from collections.abc import Sequence

from jarvise_assist import ASSIST_SYMBOLS

GroupList = tuple[tuple[str, tuple[str, ...]], ...]

_GROUP_NAME_RE = re.compile(r"[a-z0-9_]+")
_SYMBOL_RE = re.compile(r"[A-Z0-9]+USDT")

UNMAPPED_SYMBOL = "unmapped_symbol"


def groups_canonical_text(groups: Sequence[tuple[str, Sequence[str]]]) -> str:
    """Canonical ``name=SYM,SYM;name=SYM`` text. Groups and symbols are sorted."""
    ordered = tuple((name, tuple(sorted(symbols))) for name, symbols in sorted(groups))
    return ";".join(f"{name}={','.join(symbols)}" for name, symbols in ordered)


def default_corr_groups() -> GroupList:
    """crypto = the seven ``ASSIST_SYMBOLS``, gold = ``PAXGUSDT``."""
    return (
        ("crypto", tuple(sorted(ASSIST_SYMBOLS))),
        ("gold", ("PAXGUSDT",)),
    )


def default_corr_groups_text() -> str:
    """crypto = the seven ``ASSIST_SYMBOLS``, gold = ``PAXGUSDT``, canonical order."""
    return groups_canonical_text(default_corr_groups())


def parse_groups_text(value: object) -> GroupList:
    """Parse ``name=SYM,SYM;name=SYM`` into canonical groups.

    Names match ``[a-z0-9_]+``. Symbols are uppercase ``[A-Z0-9]+USDT``.
    A symbol is in at most one group. Whitespace is rejected.
    """
    if type(value) is not str or value == "" or any(ch.isspace() for ch in value):
        raise ValueError("groups")
    if value.startswith(";") or value.endswith(";") or ";;" in value:
        raise ValueError("groups")
    seen_names: set[str] = set()
    seen_symbols: set[str] = set()
    parsed: list[tuple[str, tuple[str, ...]]] = []
    for part in value.split(";"):
        if part.count("=") != 1:
            raise ValueError("groups")
        name, symbols_text = part.split("=", 1)
        if _GROUP_NAME_RE.fullmatch(name) is None or name in seen_names:
            raise ValueError("groups")
        if (
            symbols_text == ""
            or symbols_text.startswith(",")
            or symbols_text.endswith(",")
            or ",," in symbols_text
        ):
            raise ValueError("groups")
        symbols = tuple(symbols_text.split(","))
        for symbol in symbols:
            if _SYMBOL_RE.fullmatch(symbol) is None or symbol in seen_symbols:
                raise ValueError("groups")
            seen_symbols.add(symbol)
        seen_names.add(name)
        parsed.append((name, symbols))
    if not parsed:
        raise ValueError("groups")
    return tuple((name, tuple(sorted(symbols))) for name, symbols in sorted(parsed))


def group_of(symbol: str, groups: Sequence[tuple[str, tuple[str, ...]]]) -> str | None:
    """Group name for ``symbol``, or ``None`` when the symbol is in no group.

    A symbol listed twice raises ``ValueError``. Matching is case-sensitive.
    """
    if type(symbol) is not str:
        raise TypeError("symbol")
    found: str | None = None
    for name, symbols in groups:
        if symbol in symbols:
            if found is not None:
                raise ValueError("quick_corr_groups")
            found = name
    return found
