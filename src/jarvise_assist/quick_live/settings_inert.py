"""Hidden inert Quick registry.

Separate from the Quick config registry. Not shown by ``q settings``. No callback
reads or writes these keys.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InertSetting:
    """One hidden setting. ``default`` lies inside ``minimum``..``maximum``."""

    key: str
    alias: str
    default: int
    minimum: int
    maximum: int


# PR-1 registers one key. Further inert keys are added here, not in the visible registry.
INERT_REGISTRY: tuple[InertSetting, ...] = (
    InertSetting(
        key="quick_db_busy_ms",
        alias="dbbusy",
        default=3000,
        minimum=500,
        maximum=15000,
    ),
)


def inert_by_name(key_or_alias: str) -> InertSetting | None:
    """Resolve a hidden key or alias. Unknown names return None."""
    needle = str(key_or_alias).strip().lower()
    for entry in INERT_REGISTRY:
        if needle in {entry.key.lower(), entry.alias.lower()}:
            return entry
    return None
