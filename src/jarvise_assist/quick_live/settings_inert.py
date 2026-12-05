"""Hidden inert Quick registry.

Separate from the Quick config registry. Not shown by ``q settings``. No callback
reads or writes these keys.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

InertKind = Literal["int", "codes"]

# Spec §5.3 default reject list. Band codes stay out until D-4.
DEFAULT_REJECT_CODES: tuple[int, ...] = (-1111, -2019, -4164, -4045, -4120, -5022)


def parse_reject_codes(value: object) -> tuple[int, ...]:
    """Accept a non-empty tuple of distinct negative Binance codes."""
    if type(value) is not tuple or not value:
        raise ValueError("quick_reject_codes")
    codes: list[int] = []
    for item in value:
        if type(item) is not int or item >= 0:
            raise ValueError("quick_reject_codes")
        codes.append(item)
    if len(set(codes)) != len(codes):
        raise ValueError("quick_reject_codes")
    return tuple(codes)


@dataclass(frozen=True)
class InertSetting:
    """One hidden setting.

    ``kind="int"`` stores an integer inside ``minimum``..``maximum``.
    ``kind="codes"`` stores a non-empty tuple of distinct negative Binance codes.
    """

    key: str
    alias: str
    default: int | tuple[int, ...]
    minimum: int | None = None
    maximum: int | None = None
    kind: InertKind = "int"

    def __post_init__(self) -> None:
        if self.kind == "int":
            if type(self.default) is not int or self.minimum is None or self.maximum is None:
                raise ValueError(self.key)
            if not self.minimum <= self.default <= self.maximum:
                raise ValueError(self.key)
            return
        if self.kind == "codes":
            parse_reject_codes(self.default)
            return
        raise ValueError(self.kind)


# Hidden from ``q settings``. Aliases must not collide with ``QUICK_CONFIG``.
INERT_REGISTRY: tuple[InertSetting, ...] = (
    InertSetting(
        key="quick_db_busy_ms",
        alias="dbbusy",
        default=3000,
        minimum=500,
        maximum=15000,
    ),
    InertSetting(
        key="quick_guard_lease_s",
        alias="qlease",
        default=15,
        minimum=10,
        maximum=120,
    ),
    InertSetting(
        key="quick_lease_renew_s",
        alias="qrenew",
        default=5,
        minimum=2,
        maximum=60,
    ),
    InertSetting(
        key="quick_dispatch_valid_ms",
        alias="qdvalid",
        default=3000,
        minimum=500,
        maximum=10000,
    ),
    InertSetting(
        key="quick_fence_margin_ms",
        alias="qfmargin",
        default=500,
        minimum=100,
        maximum=5000,
    ),
    InertSetting(
        key="quick_takeover_budget_s",
        alias="qtkbudget",
        default=2,
        minimum=1,
        maximum=30,
    ),
    InertSetting(
        key="quick_protective_dup_max",
        alias="qpdup",
        default=1,
        minimum=0,
        maximum=3,
    ),
    InertSetting(
        key="quick_close_dup_max",
        alias="qcdup",
        default=1,
        minimum=0,
        maximum=2,
    ),
    InertSetting(
        key="quick_unknown_poll_s",
        alias="qupoll",
        default=5,
        minimum=1,
        maximum=60,
    ),
    InertSetting(
        key="quick_unknown_alert_s",
        alias="qualert",
        default=60,
        minimum=10,
        maximum=900,
    ),
    InertSetting(
        key="quick_reject_codes",
        alias="qrcodes",
        default=DEFAULT_REJECT_CODES,
        kind="codes",
    ),
)


def inert_by_name(key_or_alias: str) -> InertSetting | None:
    """Resolve a hidden key or alias. Unknown names return None."""
    needle = str(key_or_alias).strip().lower()
    for entry in INERT_REGISTRY:
        if needle in {entry.key.lower(), entry.alias.lower()}:
            return entry
    return None


def parse_inert_int(key: str, value: object) -> int:
    """Accept an in-range integer for an int setting. Booleans are refused."""
    entry = inert_by_name(key)
    if entry is None or entry.kind != "int" or entry.minimum is None or entry.maximum is None:
        raise KeyError(key)
    if type(value) is not int:
        raise ValueError(key)
    if value < entry.minimum or value > entry.maximum:
        raise ValueError(key)
    return value


def inert_int(key: str) -> int:
    """Registry default for an int setting."""
    return parse_inert_int(key, inert_default(key))


def inert_default(key: str) -> int | tuple[int, ...]:
    entry = inert_by_name(key)
    if entry is None:
        raise KeyError(key)
    return entry.default
