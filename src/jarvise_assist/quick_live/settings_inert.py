"""Hidden inert Quick registry.

Separate from the Quick config registry. Not shown by ``q settings``. No callback
reads or writes these keys.

``clock`` values are zero-padded ``HH:MM`` from 00:00 through 23:59. ``7:30``
is rejected; the canonical text is ``07:30``.

``groups`` values are ``name=SYM,SYM;name=SYM``. Names match ``[a-z0-9_]+``.
Symbols are uppercase ``[A-Z0-9]+USDT``. A symbol belongs to at most one group.
The canonical text sorts group names, then symbol names inside each group.
Whitespace is rejected. A garbled value raises ``ValueError`` and is never
replaced with the default.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

from jarvise_assist import ASSIST_SYMBOLS

InertKind = Literal["int", "codes", "enum", "decimal", "clock", "groups", "seconds_list"]

# A seconds list holds one entry per wait between attempts. Close attempts top
# out at 10, so at most 9 waits are ever read.
_SECONDS_LIST_MAX = 9

# One correlation group: name, then symbols in canonical (sorted) order.
GroupList = tuple[tuple[str, tuple[str, ...]], ...]

_CLOCK_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_GROUP_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")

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


def _decimal_literal(raw: str) -> Decimal | None:
    """ASCII digits and at most one ``.``.

    No sign, exponent, underscore, or surrounding space. ``Decimal`` would
    accept ``1_5`` and non-ASCII digits such as ``١.٥``. Those are refused.
    """
    if raw == "" or raw.count(".") > 1:
        return None
    body = raw.replace(".", "", 1)
    if not body.isascii() or not body.isdigit():
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    return number


def _decimal_text(number: Decimal) -> str:
    """Canonical plain text: no exponent, no trailing zero.

    Defined before ``INERT_REGISTRY`` is built, because registering a
    ``seconds_list`` entry renders its default through ``seconds_list_text``.
    """
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def parse_seconds_list(value: object, low: Decimal, high: Decimal) -> tuple[Decimal, ...]:
    """``1,2`` style list of waits in seconds, each inside ``low``..``high``.

    One to nine entries, plain ASCII decimals, no space, no empty entry, no
    sign or exponent. Anything else raises ``ValueError``. The caller maps it
    to the setting key; a bad value is never replaced with the default.
    """
    if type(value) is not str or value == "" or any(ch.isspace() for ch in value):
        raise ValueError("seconds_list")
    parts = value.split(",")
    if len(parts) > _SECONDS_LIST_MAX:
        raise ValueError("seconds_list")
    waits: list[Decimal] = []
    for part in parts:
        number = _decimal_literal(part)
        if number is None or number < low or number > high:
            raise ValueError("seconds_list")
        waits.append(number)
    return tuple(waits)


def seconds_list_text(waits: tuple[Decimal, ...]) -> str:
    """Canonical text of a parsed list: ``1,2`` and ``0.5,30``."""
    return ",".join(_decimal_text(item) for item in waits)


def parse_clock_text(value: object) -> str:
    """Zero-padded ``HH:MM`` from 00:00 through 23:59.

    ``7:30``, ``24:00``, and surrounding space are rejected. A value that
    parses is already the canonical text.
    """
    if type(value) is not str or _CLOCK_RE.fullmatch(value) is None:
        raise ValueError("clock")
    return value


def parse_groups_text(value: object) -> GroupList:
    """Parse ``name=SYM,SYM;name=SYM`` into canonical groups.

    Names match ``[a-z0-9_]+``. Symbols are uppercase ``[A-Z0-9]+USDT``.
    A symbol is in at most one group, including twice inside one group. At
    least one group is required, and each group has at least one symbol.
    Whitespace is rejected. The result sorts groups by name and symbols by
    name, so two writings of the same membership compare equal.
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


def groups_canonical_text(groups: GroupList) -> str:
    """Canonical ``name=SYM,SYM;name=SYM`` text. Groups and symbols are sorted."""
    ordered = tuple((name, tuple(sorted(symbols))) for name, symbols in sorted(groups))
    return ";".join(f"{name}={','.join(symbols)}" for name, symbols in ordered)


def default_corr_groups_text() -> str:
    """crypto = the seven ``ASSIST_SYMBOLS``, gold = ``PAXGUSDT``, canonical order."""
    return groups_canonical_text(
        (
            ("crypto", tuple(sorted(ASSIST_SYMBOLS))),
            ("gold", ("PAXGUSDT",)),
        )
    )


@dataclass(frozen=True)
class InertSetting:
    """One hidden setting.

    ``kind="int"`` stores an integer inside ``minimum``..``maximum``.
    ``kind="codes"`` stores a non-empty tuple of distinct negative Binance codes.
    ``kind="enum"`` stores one of ``choices``.
    ``kind="decimal"`` stores a decimal string inside ``decimal_min``..``decimal_max``.
    ``kind="clock"`` stores zero-padded ``HH:MM`` from 00:00 through 23:59.
    ``kind="groups"`` stores canonical ``name=SYM,SYM;name=SYM`` text.
    ``kind="seconds_list"`` stores one to nine comma-separated waits, each inside
    ``decimal_min``..``decimal_max`` (spec §5.3 list, for example ``1,2``).
    A default of ``None`` means the setting is unset until an override is stored.
    A string default is the value used when no override is stored.
    """

    key: str
    alias: str
    default: int | str | tuple[int, ...] | None
    minimum: int | None = None
    maximum: int | None = None
    kind: InertKind = "int"
    choices: tuple[str, ...] = ()
    help: str = ""
    decimal_min: str | None = None
    decimal_max: str | None = None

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
        if self.kind == "decimal":
            if self.decimal_min is None or self.decimal_max is None:
                raise ValueError(self.key)
            low = _decimal_literal(self.decimal_min)
            high = _decimal_literal(self.decimal_max)
            if low is None or high is None or low < 0 or high < low:
                raise ValueError(self.key)
            if self.default is None:
                return
            if type(self.default) is not str:
                raise ValueError(self.key)
            parsed = _decimal_literal(self.default)
            if parsed is None or parsed < low or parsed > high:
                raise ValueError(self.key)
            return
        if self.kind == "clock":
            if type(self.default) is not str:
                raise ValueError(self.key)
            try:
                parsed_clock = parse_clock_text(self.default)
            except ValueError as exc:
                raise ValueError(self.key) from exc
            if parsed_clock != self.default:
                raise ValueError(self.key)
            return
        if self.kind == "groups":
            if type(self.default) is not str:
                raise ValueError(self.key)
            try:
                parsed_groups = parse_groups_text(self.default)
            except ValueError as exc:
                raise ValueError(self.key) from exc
            if groups_canonical_text(parsed_groups) != self.default:
                raise ValueError(self.key)
            return
        if self.kind == "seconds_list":
            if type(self.default) is not str or self.decimal_min is None or self.decimal_max is None:
                raise ValueError(self.key)
            low_s = _decimal_literal(self.decimal_min)
            high_s = _decimal_literal(self.decimal_max)
            if low_s is None or high_s is None or high_s < low_s:
                raise ValueError(self.key)
            try:
                waits = parse_seconds_list(self.default, low_s, high_s)
            except ValueError as exc:
                raise ValueError(self.key) from exc
            if seconds_list_text(waits) != self.default:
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
    InertSetting(
        key="quick_backoff_reset_s",
        alias="bakreset",
        default=300,
        minimum=30,
        maximum=3600,
        help="Quiet seconds after a cooldown ends before the next delay starts at quick_backoff_s.",
    ),
    InertSetting(
        key="account_risk_cap_u",
        alias="acctcap",
        default=None,
        kind="decimal",
        decimal_min="0.1",
        decimal_max="100",
        help="Account ceiling in U. Unset skips the Main-plus-Quick account check.",
    ),
    InertSetting(
        key="quick_ledger_reconcile_max_symbols",
        alias="ledsyms",
        default=6,
        minimum=1,
        maximum=20,
        help="Tracked symbols reconciled on one admission. Above this, refuse reconcile_budget.",
    ),
    InertSetting(
        key="quick_ledger_trade_pages_max",
        alias="ledpages",
        default=5,
        minimum=1,
        maximum=50,
        help="userTrades pages per symbol per read. A full last page refuses the read.",
    ),
    InertSetting(
        key="quick_ledger_qty_epsilon",
        alias="ledeps",
        default="0",
        kind="decimal",
        decimal_min="0",
        decimal_max="1",
        help="Quantity tolerance. 0 means exact Decimal equality.",
    ),
    InertSetting(
        key="quick_ledger_unresolved_scope",
        alias="ledunres",
        default="account",
        kind="enum",
        choices=("account", "symbol"),
        help="Where an unresolved maybe-sent attempt blocks admission.",
    ),
    InertSetting(
        key="quick_ledger_quarantine_mode",
        alias="ledqmode",
        default="derived",
        kind="enum",
        choices=("derived", "sticky"),
        help=(
            "derived clears when the contradiction clears. "
            "sticky stays latched; this PR has no owner command that clears a sticky quarantine."
        ),
    ),
    InertSetting(
        key="quick_ledger_quarantine_scope",
        alias="ledqscope",
        default="symbol",
        kind="enum",
        choices=("symbol", "account"),
        help="Where a contradicted intent blocks admission.",
    ),
    InertSetting(
        key="quick_ledger_open_exposure",
        alias="ledexp",
        default="proportional",
        kind="enum",
        choices=("proportional", "hold_planned"),
        help="OPEN-phase exposure. proportional follows open qty. hold_planned keeps the plan until flat.",
    ),
    InertSetting(
        key="quick_ledger_resolve_retry_s",
        alias="ledresol",
        default=60,
        minimum=10,
        maximum=3600,
        help="Minimum seconds before repair queries an attempt the exchange returned NOT_FOUND.",
    ),
    InertSetting(
        key="quick_ledger_funding_attribution",
        alias="ledfund",
        default="open_window",
        kind="enum",
        choices=("open_window", "symbol_all"),
        help="open_window counts a funding row only while a Quick on that symbol is open.",
    ),
    InertSetting(
        key="quick_ledger_hedge_mode_action",
        alias="ledhedge",
        default="refuse",
        kind="enum",
        choices=("refuse",),
        help="Hedge mode (positionSide other than BOTH) refuses Quick admission.",
    ),
    InertSetting(
        key="quick_ledger_algo_flag_missing_action",
        alias="ledflag",
        default="refuse",
        kind="enum",
        choices=("refuse",),
        help="An algo without explicit reduceOnly or closePosition true is main_unpriced.",
    ),
    InertSetting(
        key="quick_ledger_plan_no_attempt_ttl_s",
        alias="lednottl",
        default=900,
        minimum=60,
        maximum=86400,
        help="Seconds a plan with no attempt, ref, or fill stays reserved. Then it is flat.",
    ),
    InertSetting(
        key="quick_ledger_flat_settle_s",
        alias="ledflat",
        default=300,
        minimum=30,
        maximum=86400,
        help=(
            "Seconds a flat generation stays in read-back. "
            "Losses are complete and the symbol drops from read-back after this window."
        ),
    ),
    InertSetting(
        key="quick_ledger_algo_parent_query_s",
        alias="ledaqry",
        default=60,
        minimum=0,
        maximum=3600,
        help=(
            "Minimum seconds between queries of one childless algo parent. "
            "0 queries every reconcile. A parent already seen terminal without a child is not queried again."
        ),
    ),
    InertSetting(
        key="quick_ledger_parent_query_keep",
        alias="ledaqkp",
        default=1,
        minimum=1,
        maximum=64,
        help=(
            "Parent-query audit rows kept per attempt and algo id. "
            "The latest mark is the one that throttles. 1 keeps a single row."
        ),
    ),
    InertSetting(
        key="quick_ledger_settle_known_ids_max",
        alias="ledkids",
        default=1000,
        minimum=1,
        maximum=10000,
        help=(
            "Trade ids stored on an external-settle ack. Only ids above "
            "the generation floor count. Above this, clear is refused."
        ),
    ),
    InertSetting(
        key="quick_main_sweep_exempt",
        alias="qswex",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help=(
            "on: unscoped Main jv- sweeps skip Quick client ids Quick may still "
            "own (not TERMINAL, not ABORTED). off: those sweeps cancel every "
            "jv- algo id and do not read Quick attempt or order-ref rows. "
            "off still reads this setting row."
        ),
    ),
    InertSetting(
        key="shared_reservation_ttl_s",
        alias="rsvttl",
        default=600,
        minimum=60,
        maximum=3600,
        help=(
            "Seconds a held Main reservation stays visible after it was created. "
            "Readers ignore an older row only when its Main intent is terminal or missing. "
            "A non-terminal intent keeps counting. Readers never delete the row."
        ),
    ),
    InertSetting(
        key="venue_window_hold_alert_min",
        alias="vwhold",
        default=30,
        minimum=5,
        maximum=180,
        help=(
            "Minutes between repeat owner alerts while recovery holds a stop "
            "because the venue window is blocked. A missing or garbled value "
            "uses the default. Alert only: no order, and the 2 hour stale report stays."
        ),
    ),
    InertSetting(
        key="quick_recv_window_ms",
        alias="qrecv",
        default=5000,
        minimum=1000,
        maximum=10000,
        help="recvWindow on Quick reads, in milliseconds. A missing or garbled value uses the default.",
    ),
    InertSetting(
        key="quick_write_recv_window_ms",
        alias="qwrecv",
        default=3000,
        minimum=500,
        maximum=10000,
        help=(
            "recvWindow on Quick writes, in milliseconds. "
            "quick_dispatch_valid_ms must be at least this value. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_time_sync_min",
        alias="qsync",
        default=10,
        minimum=1,
        maximum=60,
        help="Minutes a Quick clock estimate may be reused. A missing or garbled value uses the default.",
    ),
    InertSetting(
        key="quick_max_clock_skew_ms",
        alias="qskew",
        default=1000,
        minimum=100,
        maximum=5000,
        help=(
            "Refuse a Quick write that is not protective when |offset| + uncertainty "
            "exceeds this many milliseconds. A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_http_timeout_s",
        alias="qhttp",
        default=10,
        minimum=3,
        maximum=30,
        help="HTTP timeout for Quick reads and public calls, in seconds. A missing or garbled value uses the default.",
    ),
    InertSetting(
        key="quick_write_timeout_s",
        alias="qwhttp",
        default=3,
        minimum=1,
        maximum=10,
        help=(
            "HTTP timeout for Quick writes, in seconds. "
            "It must be at most quick_write_recv_window_ms/1000. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_probe_limit_dev_pct",
        alias="qfar",
        default=20,
        minimum=5,
        maximum=50,
        help=(
            "Percent the demo probe limit sits away from the mark, on the non-marketable side. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_protect_stale_exinfo_max_min",
        alias="qpexinfo",
        default=1440,
        minimum=60,
        maximum=10080,
        help=(
            "Minutes a protective, close, or cancel leg may keep using a cached exchangeInfo "
            "after a refresh fails. An entry stays on a fresh cache. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_protect_stale_clock_max_min",
        alias="qpclock",
        default=60,
        minimum=10,
        maximum=1440,
        help=(
            "Minutes a protective, close, or cancel leg may keep using a clock estimate "
            "after a time refresh fails. An entry never signs with a stale offset. "
            "Must be at least quick_time_sync_min. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_protect_stale_alert_min",
        alias="qpalert",
        default=15,
        minimum=1,
        maximum=120,
        help=(
            "Minutes between repeated alerts that a protective leg is using a stale "
            "clock or exchangeInfo cache, per venue and kind. "
            "A missing or garbled value uses the default."
        ),
    ),
    InertSetting(
        key="quick_exchange_info_fail_backoff_s",
        alias="qxback",
        default=60,
        minimum=5,
        maximum=600,
        help=(
            "Seconds to wait after a failed exchangeInfo refresh before fetching again. "
            "A strict caller during the wait fails closed. A protective caller may keep "
            "a stale cache inside its own bound. A missing or garbled value uses the default."
        ),
    ),
    # PR-7a risk policy. Hidden until a later PR wires admission. Not enforced here.
    InertSetting(
        key="quick_day_loss_cap_r",
        alias="qdcapr",
        default="2",
        kind="decimal",
        decimal_min="0",
        decimal_max="10",
        help="Daily gross-loss cap in U. 0 turns this leg off.",
    ),
    InertSetting(
        key="quick_day_loss_cap_pct",
        alias="qdcapp",
        default="1.0",
        kind="decimal",
        decimal_min="0",
        decimal_max="10",
        help="Daily gross-loss cap as a percent of day-start equity. 0 turns this leg off.",
    ),
    InertSetting(
        key="quick_cap_tol_pct",
        alias="qcaptol",
        default="2",
        kind="decimal",
        decimal_min="0",
        decimal_max="10",
        help="Percent added to the daily cap before the strict-greater test.",
    ),
    InertSetting(
        key="quick_day_reset_time",
        alias="qdreset",
        default="00:00",
        kind="clock",
        help="Day boundary as HH:MM in Asia/Bangkok. Default 00:00 is decision D2.",
    ),
    InertSetting(
        key="quick_max_consec_losses",
        alias="qstreak",
        default=2,
        minimum=0,
        maximum=20,
        help="Consecutive losing bot Quicks that stop new entries. 0 turns the lock off.",
    ),
    InertSetting(
        key="quick_streak_min_r",
        alias="qstrmin",
        default="0.1",
        kind="decimal",
        decimal_min="0",
        decimal_max="1",
        help="Absolute net R that counts as a loss or a win. A smaller move is flat.",
    ),
    InertSetting(
        key="quick_max_concurrent",
        alias="qconc",
        default=2,
        minimum=1,
        maximum=5,
        help="Most non-flat bot Quicks at once.",
    ),
    InertSetting(
        key="quick_corr_groups",
        alias="qgroups",
        default=default_corr_groups_text(),
        kind="groups",
        help="Correlation groups. Canonical text sorts names, then symbols.",
    ),
    InertSetting(
        key="quick_group_same_dir_cap",
        alias="qgrpcap",
        default=1,
        minimum=1,
        maximum=3,
        help="Most bot Quicks in one group on one side. The smaller of this and same-side wins.",
    ),
    InertSetting(
        key="quick_cost_notional_per_u",
        alias="qcostu",
        default="10",
        kind="decimal",
        decimal_min="1",
        decimal_max="100",
        help="Reference notional in U, used only for the settings-time cost margin.",
    ),
    InertSetting(
        key="quick_funding_horizon_h",
        alias="qfundh",
        default=8,
        minimum=0,
        maximum=24,
        help="Hours of expected funding in the settings-time cost margin.",
    ),
    InertSetting(
        key="quick_funding_est_bps_per_8h",
        alias="qfundb",
        default="1",
        kind="decimal",
        decimal_min="0",
        decimal_max="50",
        help="Expected funding in bps per 8 hours for the settings-time cost margin.",
    ),
    InertSetting(
        key="quick_feed_interval_s",
        alias="qfeediv",
        default=30,
        minimum=5,
        maximum=600,
        help="How often a later scheduler would run one Quick feed pass, in seconds.",
    ),
    InertSetting(
        key="quick_equity_sample_interval_s",
        alias="qeqiv",
        default=300,
        minimum=0,
        maximum=3600,
        help="Minimum seconds between equity samples on a feed pass. 0 turns sampling off.",
    ),
    InertSetting(
        key="quick_feed_stale_mult",
        alias="qfeedst",
        default=3,
        minimum=1,
        maximum=20,
        help="Feed age over this many intervals is stale.",
    ),
    InertSetting(
        key="quick_alert_fail_passes",
        alias="qfailn",
        default=3,
        minimum=1,
        maximum=20,
        help="Consecutive feed failures before one alert. A success resets the count.",
    ),
    InertSetting(
        key="quick_guard_interval_s",
        alias="qgivi",
        default=10,
        minimum=3,
        maximum=60,
        help="Seconds between protection-lane pass starts.",
    ),
    InertSetting(
        key="quick_guard_interval_max_s",
        alias="qgivx",
        default=60,
        minimum=10,
        maximum=300,
        help="Upper bound for the protection-lane interval.",
    ),
    InertSetting(
        key="quick_trades_max_pages",
        alias="qtrpg",
        default=2,
        minimum=1,
        maximum=10,
        help="Guard-lane userTrades pages per symbol. Not the ledger page cap.",
    ),
    InertSetting(
        key="quick_trades_page_limit",
        alias="qtrlim",
        default=500,
        minimum=50,
        maximum=1000,
        help="Guard-lane userTrades rows per page.",
    ),
    InertSetting(
        key="quick_id_resolve_budget_s",
        alias="qidbud",
        default=1,
        minimum=0,
        maximum=10,
        help="Seconds budgeted to resolve attempt ids inside one guard wave.",
    ),
    InertSetting(
        key="quick_guard_stretch_mult",
        alias="qgstr",
        default=2,
        minimum=1,
        maximum=4,
        help="Stretch factor for non-protective work only. The guard lane does not use it.",
    ),
    InertSetting(
        key="quick_guard_grace_s",
        alias="qggrc",
        default=5,
        minimum=0,
        maximum=30,
        help="Seconds the protective guard waits before re-placing a missing stop.",
    ),
    InertSetting(
        key="quick_guard_symbol_budget_s",
        alias="qgsym",
        default=4,
        minimum=1,
        maximum=15,
        help="Seconds of reads allowed for one symbol in a guard pass.",
    ),
    InertSetting(
        key="quick_guard_read_timeout_s",
        alias="qgrto",
        default=3,
        minimum=1,
        maximum=10,
        help="Per-read timeout for one guard request.",
    ),
    InertSetting(
        key="quick_guard_parallel",
        alias="qgpar",
        default=4,
        minimum=1,
        maximum=8,
        help="Width of one alert-only guard wave. PR-4b restores use the reserve, not this pass.",
    ),
    InertSetting(
        key="quick_guard_pass_reserve",
        alias="qgres",
        default=1,
        minimum=1,
        maximum=8,
        help="Read-pass slots kept free while protective tasks run. Alert mode does not subtract them.",
    ),
    InertSetting(
        key="quick_restore_max_parallel",
        alias="qrest",
        default=3,
        minimum=1,
        maximum=8,
        help="Cap on concurrent protective tasks, also bounded by guard parallel minus the pass reserve.",
    ),
    InertSetting(
        key="quick_reread_budget_s",
        alias="qrrbud",
        default=10,
        minimum=1,
        maximum=30,
        help="Seconds budgeted for a later re-read. Used by the SLA formula.",
    ),
    InertSetting(
        key="quick_protect_write_budget_s",
        alias="qpwbud",
        default=3,
        minimum=1,
        maximum=15,
        help="Seconds one protective write may take. Past it the restore is not claimed and the no-proof alert fires.",
    ),
    InertSetting(
        key="quick_verify_reads",
        alias="qvrd",
        default=3,
        minimum=1,
        maximum=10,
        help="How many reads verify a re-placed stop on the book. Also priced in the SLA formula.",
    ),
    InertSetting(
        key="quick_verify_gap_ms",
        alias="qvgap",
        default=1000,
        minimum=200,
        maximum=5000,
        help="Gap between later verify reads, in milliseconds.",
    ),
    InertSetting(
        key="quick_dispatch_horizon_s",
        alias="qdhor",
        default=8,
        minimum=2,
        maximum=60,
        help="Crash-bound dispatch horizon in seconds.",
    ),
    InertSetting(
        key="quick_sla_detect_s",
        alias="qslad",
        default=45,
        minimum=10,
        maximum=120,
        help="Detection bound threshold in seconds.",
    ),
    InertSetting(
        key="quick_sla_restore_s",
        alias="qslar",
        default=60,
        minimum=10,
        maximum=180,
        help="Restoration bound threshold in seconds.",
    ),
    InertSetting(
        key="quick_sla_crash_s",
        alias="qslac",
        default=75,
        minimum=20,
        maximum=300,
        help="In-process crash detection bound threshold in seconds.",
    ),
    InertSetting(
        key="quick_hb_miss_mult",
        alias="qhbms",
        default=3,
        minimum=2,
        maximum=10,
        help="Heartbeat misses before a later watchdog alerts.",
    ),
    InertSetting(
        key="quick_watchdog_poll_s",
        alias="qwdog",
        default=5,
        minimum=1,
        maximum=60,
        help="Later watchdog poll interval in seconds.",
    ),
    InertSetting(
        key="quick_watchdog_scope",
        alias="qwdscp",
        default="armed",
        kind="enum",
        choices=("armed", "always"),
        help="Watchdog pages while a trade is armed, or also when the guard heartbeat is missing.",
    ),
    InertSetting(
        key="quick_alert_repeat_min",
        alias="qarep",
        default=5,
        minimum=1,
        maximum=60,
        help="Minutes before the same Quick alert may send again.",
    ),
    InertSetting(
        key="quick_alert_queue_max",
        alias="qaque",
        default=50,
        minimum=10,
        maximum=500,
        help="In-memory cap for Quick alerts waiting to send.",
    ),
    InertSetting(
        key="quick_last_price_max_age_ms",
        alias="qlast",
        default=3000,
        minimum=300,
        maximum=10000,
        help="Max age of a last price before an owner CONTRACT_PRICE stop is ignored.",
    ),
    InertSetting(
        key="quick_unarmed_alert_on",
        alias="qunarm",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help="Alert when a feed pass already saw a position with no armed row.",
    ),
    InertSetting(
        key="quick_guard_accept_owner_stop",
        alias="qgows",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help="Whether an owner STOP_MARKET may count as coverage.",
    ),
    InertSetting(
        key="quick_guard_accept_owner_trigger",
        alias="qgowt",
        default="mark,last",
        kind="enum",
        choices=("mark", "last", "mark,last"),
        help="Owner trigger sources that may count. mark is MARK_PRICE, last is CONTRACT_PRICE.",
    ),
    InertSetting(
        key="quick_guard_accept_price_protect",
        alias="qgopp",
        default="off",
        kind="enum",
        choices=("on", "off"),
        help="Whether a priceProtect stop may count as coverage.",
    ),
    InertSetting(
        key="quick_monitor_restart_backoff_s",
        alias="qmback",
        default=5,
        minimum=1,
        maximum=300,
        help="Seconds to wait before restarting a crashed monitor lane.",
    ),
    InertSetting(
        key="quick_monitor_restart_alert_after",
        alias="qmalrt",
        default=3,
        minimum=1,
        maximum=20,
        help="Consecutive lane crashes before one restart alert.",
    ),
    InertSetting(
        key="quick_monitor_healthy_passes_reset",
        alias="qhpass",
        default=3,
        minimum=1,
        maximum=100,
        help="Consecutive healthy lane passes before the crash count resets.",
    ),
    InertSetting(
        key="quick_monitor_restart_backoff_max_s",
        alias="qbmaxm",
        default=300,
        minimum=5,
        maximum=3600,
        help="Cap in seconds for the lane restart backoff. Must be at least the base.",
    ),
    InertSetting(
        key="quick_alert_flush_max",
        alias="qflush",
        default=5,
        minimum=1,
        maximum=50,
        help="Most queued Quick alerts one pass may send after its reads.",
    ),
    InertSetting(
        key="quick_alert_send_timeout_s",
        alias="qasnto",
        default=3,
        minimum=1,
        maximum=15,
        help="Per-send Telegram timeout in seconds. The pass flushes after its reads.",
    ),
    InertSetting(
        key="quick_guard_incomplete_grace_passes",
        alias="qincgr",
        default=4,
        minimum=1,
        maximum=60,
        help="Covered-but-blocked passes before the incomplete Telegram alert. The event is not delayed.",
    ),
    # PR-4a-3 observation. Spread sampling is off until the owner turns it on.
    InertSetting(
        key="quick_spread_sampling_on",
        alias="qspon",
        default="off",
        kind="enum",
        choices=("on", "off"),
        help="Spread and mark-last sampling on the live public host. Off makes no request.",
    ),
    InertSetting(
        key="quick_spread_sample_interval_s",
        alias="qspriv",
        default=300,
        minimum=30,
        maximum=3600,
        help="Seconds between interval spread samples while sampling is on.",
    ),
    InertSetting(
        key="quick_spread_retention_days",
        alias="qspret",
        default=30,
        minimum=1,
        maximum=365,
        help="Days a spread sample row is kept before the sampler prunes it.",
    ),
    InertSetting(
        key="quick_confirm_sample_budget_ms",
        alias="qcfbud",
        default=1000,
        minimum=100,
        maximum=5000,
        help="Time budget of the background spread sample a Quick confirm starts.",
    ),
    InertSetting(
        key="quick_spread_bps_major",
        alias="qspmaj",
        default="3",
        kind="decimal",
        decimal_min="0.5",
        decimal_max="20",
        help="Spread threshold in bps for the seven majors. Report only in this PR.",
    ),
    InertSetting(
        key="quick_spread_bps_paxg",
        alias="qsppax",
        default="5",
        kind="decimal",
        decimal_min="0.5",
        decimal_max="20",
        help="Spread threshold in bps for PAXGUSDT. Report only in this PR.",
    ),
    InertSetting(
        key="quick_spread_pct_of_stop",
        alias="qsppct",
        default="5",
        kind="decimal",
        decimal_min="1",
        decimal_max="25",
        help="Spread ceiling as a percent of the stop distance. Report only in this PR.",
    ),
    InertSetting(
        key="quick_spread_hard_bps",
        alias="qsphard",
        default="10",
        kind="decimal",
        decimal_min="2",
        decimal_max="100",
        help="Hard spread ceiling in bps. At least both per-symbol thresholds.",
    ),
    InertSetting(
        key="quick_mark_last_dev_pct",
        alias="qmldev",
        default="0.15",
        kind="decimal",
        decimal_min="0.05",
        decimal_max="2",
        help="Mark-vs-last deviation threshold in percent for the majors. Report only.",
    ),
    InertSetting(
        key="quick_mark_last_dev_pct_paxg",
        alias="qmldevp",
        default="0.25",
        kind="decimal",
        decimal_min="0.05",
        decimal_max="2",
        help="Mark-vs-last deviation threshold in percent for PAXGUSDT. Report only.",
    ),
    InertSetting(
        key="quick_quote_max_age_rest_ms",
        alias="qqage",
        default=3000,
        minimum=300,
        maximum=10000,
        help="A REST quote older than this many ms is flagged stale.",
    ),
    InertSetting(
        key="quick_candle_close_grace_s",
        alias="qcgrace",
        default=2,
        minimum=0,
        maximum=30,
        help="A kline counts as closed only this many seconds after its close time.",
    ),
    InertSetting(
        key="quick_candle_max_age_mult",
        alias="qcagem",
        default=2,
        minimum=1,
        maximum=5,
        help="A series is stale when its newest closed bar is older than this many intervals.",
    ),
    InertSetting(
        key="quick_candle_read_limit",
        alias="qclim",
        default=50,
        minimum=5,
        maximum=1000,
        help="Bars requested per klines read.",
    ),
    # PR-4b protective guard. Read by ``protect_settings``. None of these turns
    # a write on: writes need ``JARVISE_QUICK_GUARD=on`` and the mode gates.
    InertSetting(
        key="quick_guard_max_replace",
        alias="qgmaxr",
        default=3,
        minimum=1,
        maximum=10,
        help="Failed Quick-owned stop re-places or verifies before the guard closes the bot quantity.",
    ),
    InertSetting(
        key="quick_reread_max",
        alias="qrrmax",
        default=3,
        minimum=1,
        maximum=10,
        help="Re-reads after a -2022 conflict before a stop re-place gives up for this pass.",
    ),
    InertSetting(
        key="quick_close_attempts",
        alias="qclatt",
        default=3,
        minimum=1,
        maximum=10,
        help="Reduce-only close attempts for one close. Each has its own id and attempt row.",
    ),
    InertSetting(
        key="quick_close_backoff_s",
        alias="qclbo",
        default="1,2",
        kind="seconds_list",
        decimal_min="0.2",
        decimal_max="30",
        help="Seconds before close attempt 2, 3, and so on. The last entry repeats when the list is shorter.",
    ),
    InertSetting(
        key="quick_settle_alert_passes",
        alias="qsetap",
        default=3,
        minimum=1,
        maximum=20,
        help="SETTLE_PENDING passes before the first alert.",
    ),
    InertSetting(
        key="quick_settle_max_min",
        alias="qsetmx",
        default=30,
        minimum=5,
        maximum=240,
        help="Minutes in SETTLE_PENDING before the loud repeated alert. Never releases risk.",
    ),
    InertSetting(
        key="quick_late_fill_action",
        alias="qlatef",
        default="close",
        kind="enum",
        choices=("close", "protect"),
        help="A bot fill found after an exit: close it reduce-only, or put a stop on it.",
    ),
    # PR-5a TP ladder. Appended after the protective block. The ladder writes only
    # through the PR-4b route (JARVISE_QUICK_GUARD=on plus the mode gates), so this
    # key turns nothing on by itself.
    InertSetting(
        key="quick_tp2_r",
        alias="qtp2r",
        default="2",
        kind="decimal",
        decimal_min="0",
        decimal_max="10",
        help=(
            "TP2 distance in R for the remainder. 0 turns TP2 off, otherwise 0.5 to 10, "
            "and above quick_tp1_r. Checked on writes of both keys."
        ),
    ),
    # PR-5 (spec §5.1, §3.5.3). Read only by the guard's ladder and the Quick ledger.
    InertSetting(
        key="quick_tp_retry",
        alias="qtpret",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help=(
            "A take profit the venue rejected gets a new attempt, at most quick_guard_max_replace "
            "rejections per leg. Owner cancels and unknown outcomes are never retried."
        ),
    ),
    InertSetting(
        key="quick_reduction_alloc",
        alias="qredal",
        default="owner_first",
        kind="enum",
        choices=("owner_first", "pro_rata"),
        help=(
            "How an owner or unattributed reducing trade splits between owner and bot quantity. "
            "Frozen per Quick generation at its first ledger ingest."
        ),
    ),
    # PR-5b (spec §5.1, §5.2): break-even, time stop, post-fill risk check. Read by
    # ``protect_manage`` only; writes still need the PR-4b route (guard ``on`` plus the mode gates).
    InertSetting(
        key="quick_be_after_tp1",
        alias="qbetp1",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help="Move the stop to break-even plus offset after an attributed TP1 fill. Tighten only.",
    ),
    InertSetting(
        key="quick_be_after_partial",
        alias="qbepar",
        default="off",
        kind="enum",
        choices=("on", "off"),
        help="Reserved: break-even after a manual partial close. Stays off; no consumer in PR-5b.",
    ),
    InertSetting(
        key="quick_be_offset_mode",
        alias="qbemode",
        default="fees",
        kind="enum",
        choices=("fees", "pct"),
        help="Break-even offset: the round-trip fee estimate (fees) or quick_be_offset_pct (pct).",
    ),
    InertSetting(
        key="quick_be_offset_max_r",
        alias="qbemaxr",
        default="0.25",
        kind="decimal",
        decimal_min="0.05",
        decimal_max="0.25",
        help="The break-even offset never exceeds this many R of the trade (hard cap 0.25 R).",
    ),
    InertSetting(
        key="quick_stop_mark_buffer_pct",
        alias="qsmbp",
        default="0.1",
        kind="decimal",
        decimal_min="0.01",
        decimal_max="1",
        help="A moved stop must sit at least this percent of mark (or the tick buffer, if larger) behind the mark.",
    ),
    InertSetting(
        key="quick_stop_mark_buffer_ticks",
        alias="qsmbt",
        default=2,
        minimum=1,
        maximum=20,
        help="Tick count of the moved-stop mark buffer.",
    ),
    InertSetting(
        key="quick_time_stop_on",
        alias="qtson",
        default="on",
        kind="enum",
        choices=("on", "off"),
        help="Close the bot residual at the deadline when the best excursion is below quick_time_stop_min_r.",
    ),
    InertSetting(
        key="quick_time_stop_minutes",
        alias="qtsmin",
        default=30,
        minimum=5,
        maximum=720,
        help=(
            "Wall-clock minutes from the first fill. Equals quick_time_stop_candles times the "
            "quick_time_stop_tf minutes; a write of either side re-derives the other or is refused."
        ),
    ),
    InertSetting(
        key="quick_time_stop_tf",
        alias="qtstf",
        default="5m",
        kind="enum",
        choices=("1m", "3m", "5m", "15m"),
        help="Candle grid that measures the time-stop excursion.",
    ),
    InertSetting(
        key="quick_mark_sample_s",
        alias="qmarks",
        default=5,
        minimum=1,
        maximum=60,
        help="Seconds between mark samples of the fill bar and the time-stop tail (a lane of its own).",
    ),
    InertSetting(
        key="quick_postfill_trim_pct",
        alias="qpftrim",
        default=125,
        minimum=100,
        maximum=300,
        help="Trim when the actual risk at the stop exceeds this percent of the planned all-in risk.",
    ),
    InertSetting(
        key="quick_postfill_close_pct",
        alias="qpfclose",
        default=200,
        minimum=100,
        maximum=300,
        help="Close when the actual risk at the stop exceeds this percent of plan. Above the trim percent.",
    ),
    InertSetting(
        key="quick_postfill_atr_mult",
        alias="qpfatrm",
        default="0.25",
        kind="decimal",
        decimal_min="0",
        decimal_max="2",
        help="Close when the stop is within this many ATR of the mark. 0 turns the ATR check off.",
    ),
    InertSetting(
        key="quick_postfill_atr_tf",
        alias="qpfatrt",
        default="1h",
        kind="enum",
        choices=("15m", "1h", "4h"),
        help="Candle interval of the post-fill ATR.",
    ),
    InertSetting(
        key="quick_postfill_atr_period",
        alias="qpfatrp",
        default=14,
        minimum=5,
        maximum=100,
        help="Bars of the post-fill ATR.",
    ),
    InertSetting(
        key="quick_postfill_atr_missing_action",
        alias="qpfatra",
        default="skip_alert",
        kind="enum",
        choices=("skip_alert",),
        help="Missing or stale ATR skips the ATR close condition and alerts once. The only value.",
    ),
)


# Append-only order of the PR-7a keys. Admission does not read them in this PR.
POLICY_KEYS: tuple[str, ...] = (
    "quick_day_loss_cap_r",
    "quick_day_loss_cap_pct",
    "quick_cap_tol_pct",
    "quick_day_reset_time",
    "quick_max_consec_losses",
    "quick_streak_min_r",
    "quick_max_concurrent",
    "quick_corr_groups",
    "quick_group_same_dir_cap",
    "quick_cost_notional_per_u",
    "quick_funding_horizon_h",
    "quick_funding_est_bps_per_8h",
)
POLICY_KEY_SET: frozenset[str] = frozenset(POLICY_KEYS)
if tuple(entry.key for entry in INERT_REGISTRY if entry.key in POLICY_KEY_SET) != POLICY_KEYS:
    raise RuntimeError("POLICY_KEYS")

# Writes of these keys can change validate_invariants. Reset time, groups,
# streak keys, and the per-group cap stay in POLICY_KEYS and skip this check.
INVARIANT_KEYS: tuple[str, ...] = (
    "quick_day_loss_cap_r",
    "quick_day_loss_cap_pct",
    "quick_cap_tol_pct",
    "quick_max_concurrent",
    "quick_cost_notional_per_u",
    "quick_funding_horizon_h",
    "quick_funding_est_bps_per_8h",
)
INVARIANT_KEY_SET: frozenset[str] = frozenset(INVARIANT_KEYS)
if len(INVARIANT_KEYS) != len(INVARIANT_KEY_SET) or not INVARIANT_KEY_SET <= POLICY_KEY_SET:
    raise RuntimeError("INVARIANT_KEYS")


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


def inert_default(key: str) -> int | str | tuple[int, ...] | None:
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
    if entry.kind == "decimal":
        if value is None:
            return ""
        return _decimal_text(parse_inert_decimal(entry.key, value))
    if entry.kind == "clock":
        return parse_inert_clock(entry.key, value)
    if entry.kind == "groups":
        return groups_canonical_text(parse_inert_groups(entry.key, value))
    if entry.kind == "seconds_list":
        return seconds_list_text(parse_inert_seconds_list(entry.key, value))
    raise ValueError(entry.key)


def parse_inert_seconds_list(key: str, value: object) -> tuple[Decimal, ...]:
    """Accept ``1,2`` style text for a seconds_list setting. Out of range raises."""
    entry = inert_by_name(key)
    if (
        entry is None
        or entry.kind != "seconds_list"
        or entry.decimal_min is None
        or entry.decimal_max is None
    ):
        raise KeyError(key)
    try:
        return parse_seconds_list(value, Decimal(entry.decimal_min), Decimal(entry.decimal_max))
    except ValueError as exc:
        raise ValueError(entry.key) from exc


def parse_stored_inert(
    key: str, raw: str
) -> int | str | tuple[int, ...] | tuple[Decimal, ...] | Decimal | GroupList:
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
    if entry.kind == "decimal":
        return parse_inert_decimal(entry.key, raw)
    if entry.kind == "clock":
        return parse_inert_clock(entry.key, raw)
    if entry.kind == "groups":
        return parse_inert_groups(entry.key, raw)
    if entry.kind == "seconds_list":
        return parse_inert_seconds_list(entry.key, raw)
    raise ValueError(entry.key)


def parse_inert_clock(key: str, value: object) -> str:
    """Accept a canonical clock for a clock setting."""
    entry = inert_by_name(key)
    if entry is None or entry.kind != "clock":
        raise KeyError(key)
    if type(value) is not str:
        raise ValueError(entry.key)
    try:
        return parse_clock_text(value)
    except ValueError as exc:
        raise ValueError(entry.key) from exc


def parse_inert_groups(key: str, value: object) -> GroupList:
    """Accept group text for a groups setting and return the canonical groups."""
    entry = inert_by_name(key)
    if entry is None or entry.kind != "groups":
        raise KeyError(key)
    if type(value) is not str:
        raise ValueError(entry.key)
    try:
        return parse_groups_text(value)
    except ValueError as exc:
        raise ValueError(entry.key) from exc


def parse_inert_decimal(key: str, value: object) -> Decimal:
    """Accept an in-range decimal for a decimal setting. Floats are refused."""
    entry = inert_by_name(key)
    if entry is None or entry.kind != "decimal" or entry.decimal_min is None or entry.decimal_max is None:
        raise KeyError(key)
    if type(value) is Decimal:
        number = value
    elif type(value) is str:
        number_or_none = _decimal_literal(value)
        if number_or_none is None:
            raise ValueError(entry.key)
        number = number_or_none
    else:
        raise ValueError(entry.key)
    if not number.is_finite():
        raise ValueError(entry.key)
    low = Decimal(entry.decimal_min)
    high = Decimal(entry.decimal_max)
    if number < low or number > high:
        raise ValueError(entry.key)
    return number


def _plain_int(raw: str) -> bool:
    """ASCII digits only, no sign, no leading zero. Bool text is not an int.

    ``str.isdigit`` is true for non-ASCII digits. Those are rejected.
    """
    if raw == "0":
        return True
    return raw.isascii() and raw.isdigit() and raw[0] != "0"
