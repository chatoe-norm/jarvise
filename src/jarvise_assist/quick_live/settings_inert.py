"""Hidden inert Quick registry.

Separate from the Quick config registry. Not shown by ``q settings``. No callback
reads or writes these keys.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

InertKind = Literal["int", "codes", "enum"]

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
    ``kind="enum"`` stores one of ``choices``.
    """

    key: str
    alias: str
    default: int | str | tuple[int, ...]
    minimum: int | None = None
    maximum: int | None = None
    kind: InertKind = "int"
    choices: tuple[str, ...] = ()
    help: str = ""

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
        if self.kind == "enum":
            if type(self.default) is not str or self.default not in self.choices:
                raise ValueError(self.key)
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
    InertSetting(
        key="quick_ledger_snapshot_max_age_s",
        alias="ledage",
        default=10,
        minimum=1,
        maximum=120,
    ),
    InertSetting(
        key="quick_ledger_retry_max",
        alias="ledretry",
        default=3,
        minimum=1,
        maximum=10,
        help="Total attempts, including the first. 1 means no retry.",
    ),
    InertSetting(
        key="quick_ledger_snapshot_pair_retries",
        alias="ledpair",
        default=3,
        minimum=1,
        maximum=10,
    ),
    InertSetting(
        key="quick_ledger_shared_admission",
        alias="ledadm",
        default="observe",
        kind="enum",
        choices=("observe", "enforced"),
    ),
    InertSetting(
        key="quick_main_headroom_risk_u",
        alias="mhrisk",
        default=1,
        minimum=0,
        maximum=10,
    ),
    InertSetting(
        key="quick_main_headroom_algo",
        alias="mhalgo",
        default=5,
        minimum=0,
        maximum=50,
    ),
    InertSetting(
        key="quick_weight_budget_pct",
        alias="wgtpct",
        default=40,
        minimum=10,
        maximum=80,
    ),
    InertSetting(
        key="quick_protect_reserve_pct",
        alias="protres",
        default=20,
        minimum=5,
        maximum=50,
    ),
    InertSetting(
        key="quick_rate_trust_mode",
        alias="ratetrust",
        default="enforce",
        kind="enum",
        choices=("observe", "enforce"),
    ),
    InertSetting(
        key="quick_backoff_s",
        alias="bakoff",
        default=5,
        minimum=1,
        maximum=60,
    ),
    InertSetting(
        key="quick_backoff_mult",
        alias="bakmul",
        default=2,
        minimum=1,
        maximum=4,
    ),
    InertSetting(
        key="quick_backoff_max_s",
        alias="bakmax",
        default=60,
        minimum=10,
        maximum=600,
    ),
    InertSetting(
        key="quick_ratelimit_refresh_min",
        alias="rlimref",
        default=60,
        minimum=5,
        maximum=1440,
    ),
    InertSetting(
        key="quick_algo_cap",
        alias="algocap",
        default=200,
        minimum=10,
        maximum=1000,
    ),
    InertSetting(
        key="quick_algo_headroom",
        alias="algohead",
        default=5,
        minimum=1,
        maximum=50,
    ),
    InertSetting(
        key="quick_ban_default_s",
        alias="bandef",
        default=120,
        minimum=30,
        maximum=3600,
        help="Ban length when a 418 response has no Retry-After.",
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


def inert_default(key: str) -> int | str | tuple[int, ...]:
    entry = inert_by_name(key)
    if entry is None:
        raise KeyError(key)
    return entry.default


def inert_text(key: str) -> str:
    """Registry default for an enum setting."""
    entry = inert_by_name(key)
    if entry is None or entry.kind != "enum" or type(entry.default) is not str:
        raise KeyError(key)
    return entry.default


def default_inert_text(key: str) -> str:
    """Canonical text of the registry default. Used by the override table and the CLI."""
    entry = inert_by_name(key)
    if entry is None:
        raise KeyError(key)
    return canonical_inert_text(entry.key, entry.default)


def canonical_inert_text(key: str, value: object) -> str:
    """Validate ``value`` and return the text stored in the override table."""
    entry = inert_by_name(key)
    if entry is None:
        raise ValueError(key)
    if entry.kind == "int":
        if type(value) is str:
            if value != value.strip() or not _plain_int(value):
                raise ValueError(entry.key)
            value = int(value)
        return str(parse_inert_int(entry.key, value))
    if entry.kind == "enum":
        if type(value) is not str or value not in entry.choices:
            raise ValueError(entry.key)
        return value
    if entry.kind == "codes":
        parsed = value
        if type(value) is str:
            if value.strip() == "":
                raise ValueError(entry.key)
            try:
                parsed = tuple(int(part) for part in value.split(","))
            except ValueError as exc:
                raise ValueError(entry.key) from exc
        codes = parse_reject_codes(parsed)
        return ",".join(str(code) for code in codes)
    raise ValueError(entry.key)


def parse_stored_inert(key: str, raw: str) -> int | str | tuple[int, ...]:
    """Parse one override-table value. A bad value raises; it is never a default."""
    entry = inert_by_name(key)
    if entry is None:
        raise ValueError(key)
    if type(raw) is not str:
        raise ValueError(entry.key)
    if entry.kind == "int":
        if not _plain_int(raw):
            raise ValueError(entry.key)
        return parse_inert_int(entry.key, int(raw))
    if entry.kind == "enum":
        if raw not in entry.choices:
            raise ValueError(entry.key)
        return raw
    if entry.kind == "codes":
        text = canonical_inert_text(entry.key, raw)
        return parse_reject_codes(tuple(int(part) for part in text.split(",")))
    raise ValueError(entry.key)


def _plain_int(raw: str) -> bool:
    """ASCII digits only, no sign, no leading zero. Bool text is not an int.

    ``str.isdigit`` is true for non-ASCII digits. Those are rejected.
    """
    if raw == "0":
        return True
    return raw.isascii() and raw.isdigit() and raw[0] != "0"
