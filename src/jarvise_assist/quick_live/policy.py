"""Pure Quick risk policy for bot entries (PR-7a).

Nothing here reads a database, the clock, the network, or a file. The ledger
calls ``evaluate`` inside the admission transaction (PR-7b). The confirm
call-out is a later PR (D5). Hand Quick is out of scope: callers must not ask
this module about a hand entry.

The day starts at ``quick_day_reset_time`` in Asia/Bangkok. Decision D2 makes
the default 00:00, not the spec's 07:30. ``day_id`` is the calendar date of
that start. Before the reset time, the day is the previous calendar day.
``end_ms`` is the next reset and is exclusive.

``net_r`` on a closed trade is already in that trade's own planned risk (D6).
This module does not convert USDT into R.

``cap_U`` is the minimum of the enabled legs. A leg whose setting is 0 is off
and is treated as missing, not as zero. Both legs off means there is no cap
(``cap_u`` returns ``None``). The percent leg in U is
``quick_day_loss_cap_pct / risk_pct_frozen`` because one U is
``day_start_equity × risk_pct_frozen / 100``. ``risk_pct_frozen <= 0`` is
invalid: U would not be finite and positive.

The settings-time cost margin is

``c = quick_cost_notional_per_u × (2 × fee_bps_per_side + funding_bps × horizon_h / 8) / 10000``.

At the registry defaults and ``quick_fee_bps_per_side`` 6, ``c`` is 0.013.
That figure does not use a trade's realised PnL. The spec's worked example
(realised −10 and a signed fee of −1, net −11) is a ledger segment and is
PR-7b.

Unmapped symbols are refused. ``UNMAPPED_SYMBOL_ACTION`` is the spec's single
legal action and is not a setting. Group text is parsed by the inert registry.
Canonical groups sort by group name, then by symbol name.

The per-group same-direction limit is ``min(group_cap, same_side_cap)``.
The limit is per group. The global ``quick_same_side_cap`` is a separate
check the caller makes across groups. Open positions whose symbols are in no
group add to no group's count. They still count toward slots when the caller
includes them in ``held_slots``. ``held_slots`` and ``open_positions`` must
come from one ledger read. This module does not compare the two.

``consecutive_losses`` is the trailing count. A win resets that count. The
latch is ``max_consecutive_losses``: the highest running count of any ordered
prefix since the cutoff. A win resets the running count and does not clear
the peak, so a later win does not unlock the bot. PR-7b must persist the
lock for the window it was set in. A trade closed exactly at
``reenable_baseline_ms`` still counts. PR-7b stamps that baseline after the
last close it wants to forgive.

Refusal order, first match wins: ``policy_invalid``, ``unmapped_symbol``,
``streak_lock``, ``max_concurrent``, ``group_cap``, ``day_cap``. An exact tie
on the day cap is admitted (the test is strict ``>``).

``evaluate`` returns ``policy_invalid`` when ``proposed_u <= 0`` and when any
money input is negative, NaN, or infinite. A ``side`` other than ``long`` or
``short``, a negative ``reenable_baseline_ms``, and a baseline after
``now_ms`` are ``policy_invalid`` before the symbol check and the slot count.
A baseline equal to ``now_ms`` is a re-enable at the decision instant. Any
exception means refuse. The warning is ``quick_policy_refused exc=`` plus the
exception's type name and does not include values. A failure inside that log
still returns ``policy_invalid``. ``day_cap_blocks`` still raises
``ValueError`` on a negative input when a caller uses it directly.

The cap, the cost margin, the day-cap room, and a negated R run under
``decimal.localcontext`` at ``POLICY_DECIMAL_PREC``. That constant is
``decimal.DefaultContext.prec``, Decimal's working precision, not a trading
setting. The ambient context cannot change a comparison.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
from typing import Literal
from zoneinfo import ZoneInfo

from jarvise_assist.quick_live.settings_inert import (
    GroupList,
    groups_canonical_text,
    inert_by_name,
    inert_default,
    parse_clock_text,
    parse_groups_text,
    parse_inert_clock,
    parse_inert_decimal,
    parse_inert_groups,
    parse_inert_int,
    parse_stored_inert,
)

logger = logging.getLogger(__name__)

BANGKOK = ZoneInfo("Asia/Bangkok")

# Spec single-value action. Not a setting (D9 / §9).
UNMAPPED_SYMBOL_ACTION = "refuse"

POLICY_INVALID = "policy_invalid"
UNMAPPED_SYMBOL = "unmapped_symbol"
STREAK_LOCK = "streak_lock"
MAX_CONCURRENT = "max_concurrent"
GROUP_CAP = "group_cap"
DAY_CAP = "day_cap"
REFUSAL_ORDER: tuple[str, ...] = (
    POLICY_INVALID,
    UNMAPPED_SYMBOL,
    STREAK_LOCK,
    MAX_CONCURRENT,
    GROUP_CAP,
    DAY_CAP,
)

_CAP_BELOW_CONCURRENT = "cap_below_concurrent"
_CAP_MARGIN = "cap_margin"
_RISK_PCT = "risk_pct_frozen"
_FEE_BPS = "fee_bps_per_side"
_SIDES = frozenset({"long", "short"})
_ONE = Decimal(1)
_TWO = Decimal(2)
_EIGHT = Decimal(8)
_HUNDRED = Decimal(100)
_BPS = Decimal(10000)

# decimal.DefaultContext.prec. Money functions run in a local context at this
# precision so the caller's context cannot change a cap or a cost margin.
# It is Decimal's working precision, not a trading setting.
POLICY_DECIMAL_PREC = 28
_POLICY_MONEY = Context(prec=POLICY_DECIMAL_PREC)

TradeClass = Literal["loss", "win", "flat"]

# A closed-trade row is ``(closed_ms, net_r)``. ``Sequence[object]`` keeps a
# list or a namedtuple of those two fields, which ``_trade_row`` already checks.
TradeRow = tuple[int, Decimal] | Sequence[object]


class PolicyInvalid(ValueError):
    """Merged settings failed ``validate_invariants``.

    ``str(exc)`` stays ``policy_invalid``. ``reasons`` names the failed
    comparisons. ``risk_pct`` and ``fee_bps_per_side`` are the visible Quick
    values read for the check.
    """

    def __init__(
        self,
        reasons: tuple[str, ...],
        *,
        risk_pct: Decimal,
        fee_bps_per_side: Decimal,
    ) -> None:
        super().__init__(POLICY_INVALID)
        self.reasons = reasons
        self.risk_pct = risk_pct
        self.fee_bps_per_side = fee_bps_per_side

    def __str__(self) -> str:
        return POLICY_INVALID


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(name)
    return value


@dataclass(frozen=True)
class PolicySettings:
    """Resolved PR-7 numbers. Decimals are exact. ``day_reset_time`` is ``HH:MM``.

    Construction checks every field against the inert registry. A value outside
    those bounds raises ``ValueError``. That includes a negative leg, a
    tolerance or horizon below 0, and ``max_concurrent`` below 1.
    """

    day_loss_cap_r: Decimal
    day_loss_cap_pct: Decimal
    cap_tol_pct: Decimal
    day_reset_time: str
    max_consec_losses: int
    streak_min_r: Decimal
    max_concurrent: int
    corr_groups: GroupList
    group_same_dir_cap: int
    cost_notional_per_u: Decimal
    funding_horizon_h: int
    funding_est_bps_per_8h: Decimal

    def __post_init__(self) -> None:
        _require_registry_bounds(self)


@dataclass(frozen=True)
class PolicyInput:
    """One bot-Quick admission question. The caller supplies every number.

    ``closed_trades`` rows are ``(closed_ms, net_r)``. A tuple, a list, or a
    namedtuple of those two fields is accepted. ``net_r`` is that trade's own
    planned R. ``reenable_baseline_ms`` of 0 means there is no re-enable stamp.
    A trade closed exactly at ``reenable_baseline_ms`` still counts.
    ``gross_loss_u``, ``open_exposure_u``, and ``proposed_u`` are already the
    day's figures in the frozen U. This module does not attribute segments.
    ``held_slots`` and ``open_positions`` must come from one ledger read.
    A negative ``reenable_baseline_ms``, or one after ``now_ms``, is
    ``policy_invalid``. A baseline equal to ``now_ms`` is allowed.
    """

    settings: PolicySettings
    risk_pct_frozen: Decimal
    fee_bps_per_side: Decimal
    same_side_cap: int
    now_ms: int
    symbol: str
    side: str
    proposed_u: Decimal
    gross_loss_u: Decimal
    open_exposure_u: Decimal
    held_slots: int
    open_positions: tuple[tuple[str, str], ...]
    closed_trades: tuple[tuple[int, Decimal], ...]
    reenable_baseline_ms: int = 0
    # Frozen day start. ``None`` uses ``day_window(now_ms, reset)``. The ledger
    # passes the open day record so a mid-day reset change does not move the
    # streak cutoff.
    day_start_ms: int | None = None


@dataclass(frozen=True)
class PolicyDecision:
    """``ok`` is true only when ``reason`` is empty. A refusal uses one code.

    ``detail`` is a short token. An exception path uses ``exc:`` plus the
    exception type name and no values. An invariant failure lists the
    comparison names. Empty means there is no extra token.
    """

    ok: bool
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.ok != (self.reason == ""):
            raise ValueError("reason")
        if not self.ok and self.reason not in REFUSAL_ORDER:
            raise ValueError("reason")
        if type(self.detail) is not str:
            raise ValueError("detail")


def _require_registry_bounds(settings: PolicySettings) -> None:
    """Raise ``ValueError`` when a field is outside its registry bounds."""
    _require_decimal(settings.day_loss_cap_r, "quick_day_loss_cap_r")
    _require_decimal(settings.day_loss_cap_pct, "quick_day_loss_cap_pct")
    _require_decimal(settings.cap_tol_pct, "quick_cap_tol_pct")
    parse_inert_clock("quick_day_reset_time", settings.day_reset_time)
    parse_inert_int("quick_max_consec_losses", settings.max_consec_losses)
    _require_decimal(settings.streak_min_r, "quick_streak_min_r")
    parse_inert_int("quick_max_concurrent", settings.max_concurrent)
    _require_groups(settings.corr_groups)
    parse_inert_int("quick_group_same_dir_cap", settings.group_same_dir_cap)
    _require_decimal(settings.cost_notional_per_u, "quick_cost_notional_per_u")
    parse_inert_int("quick_funding_horizon_h", settings.funding_horizon_h)
    _require_decimal(settings.funding_est_bps_per_8h, "quick_funding_est_bps_per_8h")


def _require_decimal(value: object, key: str) -> None:
    if type(value) is not Decimal:
        raise ValueError(key)
    parse_inert_decimal(key, value)


def _require_groups(groups: GroupList) -> None:
    try:
        parsed = parse_groups_text(groups_canonical_text(groups))
    except (TypeError, ValueError) as exc:
        raise ValueError("quick_corr_groups") from exc
    if parsed != groups:
        raise ValueError("quick_corr_groups")


def _decimal_setting(key: str, raw: Mapping[str, str]) -> Decimal:
    if key in raw:
        if type(raw[key]) is not str:
            raise ValueError(key)
        return parse_inert_decimal(key, raw[key])
    default = inert_default(key)
    if type(default) is not str:
        raise ValueError(key)
    return parse_inert_decimal(key, default)


def _int_setting(key: str, raw: Mapping[str, str]) -> int:
    if key in raw:
        parsed = parse_stored_inert(key, raw[key])
        if type(parsed) is not int:
            raise ValueError(key)
        return parsed
    default = inert_default(key)
    if type(default) is not int:
        raise ValueError(key)
    return default


def _clock_setting(key: str, raw: Mapping[str, str]) -> str:
    if key in raw:
        parsed = parse_stored_inert(key, raw[key])
        if type(parsed) is not str:
            raise ValueError(key)
        return parsed
    default = inert_default(key)
    if type(default) is not str:
        raise ValueError(key)
    return parse_clock_text(default)


def _groups_setting(key: str, raw: Mapping[str, str]) -> GroupList:
    if key in raw:
        if type(raw[key]) is not str:
            raise ValueError(key)
        return parse_inert_groups(key, raw[key])
    default = inert_default(key)
    if type(default) is not str:
        raise ValueError(key)
    return parse_inert_groups(key, default)


def load_policy_settings(overrides: Mapping[str, str] | None = None) -> PolicySettings:
    """Build settings from the inert registry. A bad value raises ``ValueError``.

    Missing PR-7 keys use the registry default. A present PR-7 key that does
    not parse raises and is never replaced with the default. Keys must be the
    canonical registry names, not aliases. Other known inert keys are ignored.
    An unknown key raises.
    """
    if overrides is None:
        raw: Mapping[str, str] = {}
    elif isinstance(overrides, Mapping):
        raw = overrides
    else:
        raise TypeError("overrides")
    for key in raw:
        entry = inert_by_name(key)
        if entry is None or entry.key != key:
            raise ValueError(key)
    return PolicySettings(
        day_loss_cap_r=_decimal_setting("quick_day_loss_cap_r", raw),
        day_loss_cap_pct=_decimal_setting("quick_day_loss_cap_pct", raw),
        cap_tol_pct=_decimal_setting("quick_cap_tol_pct", raw),
        day_reset_time=_clock_setting("quick_day_reset_time", raw),
        max_consec_losses=_int_setting("quick_max_consec_losses", raw),
        streak_min_r=_decimal_setting("quick_streak_min_r", raw),
        max_concurrent=_int_setting("quick_max_concurrent", raw),
        corr_groups=_groups_setting("quick_corr_groups", raw),
        group_same_dir_cap=_int_setting("quick_group_same_dir_cap", raw),
        cost_notional_per_u=_decimal_setting("quick_cost_notional_per_u", raw),
        funding_horizon_h=_int_setting("quick_funding_horizon_h", raw),
        funding_est_bps_per_8h=_decimal_setting("quick_funding_est_bps_per_8h", raw),
    )


def _from_ms(now_ms: int) -> datetime:
    seconds, millis = divmod(now_ms, 1000)
    moment = datetime.fromtimestamp(seconds, tz=BANGKOK)
    if millis:
        moment = moment.replace(microsecond=millis * 1000)
    return moment


def _to_ms(moment: datetime) -> int:
    utc = moment.astimezone(UTC)
    delta = utc - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def day_window(now_ms: int, reset_hhmm: str) -> tuple[str, int, int]:
    """Return ``(day_id, start_ms, end_ms)`` for the Bangkok day that contains ``now_ms``.

    The day starts at ``reset_hhmm``. Before that clock, the day is the previous
    calendar day. ``day_id`` is ``YYYY-MM-DD`` of the start. ``end_ms`` is the
    next reset and is exclusive.
    """
    if type(now_ms) is not int:
        raise TypeError("now_ms")
    try:
        text = parse_clock_text(reset_hhmm)
    except ValueError as exc:
        raise ValueError("quick_day_reset_time") from exc
    hour = int(text[:2])
    minute = int(text[3:])
    local = _from_ms(now_ms)
    start_local = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < start_local:
        start_local = start_local - timedelta(days=1)
    end_local = start_local + timedelta(days=1)
    return start_local.strftime("%Y-%m-%d"), _to_ms(start_local), _to_ms(end_local)


def cap_u(settings: PolicySettings, risk_pct_frozen: Decimal) -> Decimal | None:
    """Minimum enabled leg, in U. ``None`` means both legs are off.

    ``risk_pct_frozen <= 0`` raises ``ValueError``. A disabled leg is omitted
    before the minimum, including when the percent leg would have divided by
    the frozen risk. Division uses ``POLICY_DECIMAL_PREC``.
    """
    with localcontext(_POLICY_MONEY):
        risk = _decimal(risk_pct_frozen, _RISK_PCT)
        if risk <= 0:
            raise ValueError(_RISK_PCT)
        legs: list[Decimal] = []
        if settings.day_loss_cap_r > 0:
            legs.append(settings.day_loss_cap_r)
        if settings.day_loss_cap_pct > 0:
            legs.append(settings.day_loss_cap_pct / risk)
        if not legs:
            return None
        return min(legs)


def cost_margin_c(settings: PolicySettings, fee_bps_per_side: Decimal) -> Decimal:
    """Settings-time cost allowance in U. A negative fee raises ``ValueError``.

    The 8 in the funding term is the hours in one funding interval. The 10000
    converts basis points. Neither is a setting. The product uses
    ``POLICY_DECIMAL_PREC``.
    """
    with localcontext(_POLICY_MONEY):
        fee = _decimal(fee_bps_per_side, _FEE_BPS)
        if fee < 0:
            raise ValueError(_FEE_BPS)
        funding = settings.funding_est_bps_per_8h * Decimal(settings.funding_horizon_h) / _EIGHT
        return settings.cost_notional_per_u * (_TWO * fee + funding) / _BPS


def validate_invariants(
    settings: PolicySettings,
    risk_pct: Decimal,
    fee_bps_per_side: Decimal,
) -> tuple[str, ...]:
    """Empty means the merged settings may be stored and used.

    Over enabled legs only: ``cap_U >= quick_max_concurrent``, then
    ``cap_U × (1 + tol/100) >= quick_max_concurrent × (1 + c)``. Both legs off
    skips both comparisons. ``risk_pct <= 0`` returns ``risk_pct_frozen`` and
    does not evaluate the comparisons. A negative fee returns
    ``fee_bps_per_side`` the same way.

    At the registry defaults with risk 0.5 and fee 6 bps the comparisons are
    ``2 >= 2`` and ``2.04 >= 2.026``. The products use ``POLICY_DECIMAL_PREC``.
    """
    with localcontext(_POLICY_MONEY):
        risk = _decimal(risk_pct, _RISK_PCT)
        fee = _decimal(fee_bps_per_side, _FEE_BPS)
        if risk <= 0:
            return (_RISK_PCT,)
        if fee < 0:
            return (_FEE_BPS,)
        limit = cap_u(settings, risk)
        if limit is None:
            return ()
        reasons: list[str] = []
        concurrent = Decimal(settings.max_concurrent)
        if limit < concurrent:
            reasons.append(_CAP_BELOW_CONCURRENT)
        left = limit * (_ONE + settings.cap_tol_pct / _HUNDRED)
        right = concurrent * (_ONE + cost_margin_c(settings, fee))
        if left < right:
            reasons.append(_CAP_MARGIN)
        return tuple(reasons)


def day_cap_blocks(
    gross_loss_u: Decimal,
    open_exposure_u: Decimal,
    proposed_u: Decimal,
    cap: Decimal | None,
    tol_pct: Decimal,
) -> bool:
    """Refuse when ``gross + exposure + proposed > cap × (1 + tol/100)``.

    A tie is admitted. ``cap is None`` never blocks. A negative input raises
    ``ValueError``, including when the cap is off. A zero ``proposed_u`` is a
    legal input here. ``evaluate`` refuses that zero on its own. The room uses
    ``POLICY_DECIMAL_PREC``.
    """
    with localcontext(_POLICY_MONEY):
        gross = _decimal(gross_loss_u, "gross_loss_u")
        exposure = _decimal(open_exposure_u, "open_exposure_u")
        proposed = _decimal(proposed_u, "proposed_u")
        tol = _decimal(tol_pct, "tol_pct")
        if gross < 0 or exposure < 0 or proposed < 0 or tol < 0:
            raise ValueError("day_cap")
        if cap is None:
            return False
        limit = _decimal(cap, "cap")
        if limit < 0:
            raise ValueError("cap")
        room = limit * (_ONE + tol / _HUNDRED)
        return gross + exposure + proposed > room


def day_cap_blocks_usdt(
    loss_usdt: Decimal,
    open_exposure_u: Decimal,
    proposed_u: Decimal,
    unit_usdt: Decimal,
    equity_usdt: Decimal,
    cap_r: Decimal,
    cap_pct: Decimal,
    tol_pct: Decimal,
) -> bool:
    """Refuse when the exact USDT total is strictly above the tighter leg.

    The percent leg is ``equity × cap_pct / 100``. The R leg is ``cap_r × unit``.
    A leg of 0 is off. Both off never blocks. Dividing the loss by U and then
    rounding the room can refuse a total that equals the cap. This comparison
    does not do that. A tie is admitted. A negative input raises ``ValueError``.
    """
    with localcontext(_POLICY_MONEY):
        loss = _decimal(loss_usdt, "loss_usdt")
        exposure = _decimal(open_exposure_u, "open_exposure_u")
        proposed = _decimal(proposed_u, "proposed_u")
        unit = _decimal(unit_usdt, "unit_usdt")
        equity = _decimal(equity_usdt, "equity_usdt")
        r_leg = _decimal(cap_r, "cap_r")
        pct_leg = _decimal(cap_pct, "cap_pct")
        tol = _decimal(tol_pct, "tol_pct")
        if min(loss, exposure, proposed, tol, r_leg, pct_leg) < 0:
            raise ValueError("day_cap")
        legs: list[Decimal] = []
        if r_leg > 0:
            if not unit.is_finite() or unit <= 0:
                raise ValueError("unit_usdt")
            legs.append(r_leg * unit)
        if pct_leg > 0:
            if not equity.is_finite() or equity <= 0:
                raise ValueError("equity_usdt")
            legs.append(equity * pct_leg / _HUNDRED)
        if not legs:
            return False
        if not unit.is_finite() or unit <= 0:
            raise ValueError("unit_usdt")
        room = min(legs) * (_ONE + tol / _HUNDRED)
        total = loss + (exposure + proposed) * unit
        return total > room


def classify_trade(net_r: Decimal, min_r: Decimal) -> TradeClass:
    """``loss`` when ``net_r <= -min_r``, ``win`` when ``net_r >= +min_r``, else ``flat``.

    ``net_r`` is already in the trade's own planned R. When both predicates
    match, which is only ``net_r == 0`` and ``min_r == 0``, the trade is
    ``flat`` so an exact zero neither extends nor resets the streak. The
    negation uses ``POLICY_DECIMAL_PREC``.
    """
    with localcontext(_POLICY_MONEY):
        return _classify_trade(net_r, min_r)


def _classify_trade(net_r: Decimal, min_r: Decimal) -> TradeClass:
    """Same rules as ``classify_trade``. The caller owns the decimal context."""
    net = _decimal(net_r, "net_r")
    band = _decimal(min_r, "min_r")
    if band < 0:
        raise ValueError("min_r")
    is_loss = net <= -band
    is_win = net >= band
    if is_loss and is_win:
        return "flat"
    if is_loss:
        return "loss"
    if is_win:
        return "win"
    return "flat"


def consecutive_losses(
    trades: Sequence[TradeRow],
    *,
    day_start_ms: int,
    reenable_baseline_ms: int,
    min_r: Decimal,
) -> int:
    """Count the trailing losses at or after ``max(day_start_ms, reenable_baseline_ms)``.

    Trades are ordered by ``closed_ms``, then by descending ``net_r``, so a
    loss at the same ``closed_ms`` counts after a win or a flat. Both input
    orders give the same count. A win resets the count to 0. A flat trade
    neither extends nor resets it. Trades closed before the cutoff are
    ignored. A trade closed exactly at the cutoff still counts, including
    exactly at ``reenable_baseline_ms``. PR-7b stamps that baseline after the
    last close it wants to forgive. ``net_r`` is the trade's own planned R.

    The count is the trailing tally only. ``max_consecutive_losses`` is the
    latch: a later win resets this tally and does not clear that peak.

    Each row is a 2-item sequence: a tuple, a list, or a namedtuple. A wrong
    shape raises ``ValueError("trade_row")``. Every ``net_r`` is checked
    before ordering. It must be a finite ``Decimal``. Anything else raises
    ``ValueError("net_r")``, including a trade closed before the cutoff.
    The cutoff, the order, and each classification share one
    ``decimal.localcontext`` at ``POLICY_DECIMAL_PREC``.
    """
    if type(day_start_ms) is not int or type(reenable_baseline_ms) is not int:
        raise TypeError("day_start_ms")
    checked = tuple(_trade_row(item) for item in trades)
    with localcontext(_POLICY_MONEY):
        cutoff = day_start_ms if day_start_ms >= reenable_baseline_ms else reenable_baseline_ms
        ordered = sorted(checked, key=lambda item: (item[0], -item[1]))
        count = 0
        for closed_ms, net_r in ordered:
            if closed_ms < cutoff:
                continue
            kind = _classify_trade(net_r, min_r)
            if kind == "loss":
                count += 1
            elif kind == "win":
                count = 0
        return count


def max_consecutive_losses(
    trades: Sequence[TradeRow],
    *,
    day_start_ms: int,
    reenable_baseline_ms: int,
    min_r: Decimal,
) -> int:
    """Peak running loss count at or after ``max(day_start_ms, reenable_baseline_ms)``.

    Ordering and the cutoff match ``consecutive_losses``. A loss raises the
    running count and the peak. A win resets the running count and leaves the
    peak. A flat does neither. A later win therefore does not clear a latch
    that an earlier prefix already reached. A trade closed exactly at
    ``reenable_baseline_ms`` still counts.
    """
    if type(day_start_ms) is not int or type(reenable_baseline_ms) is not int:
        raise TypeError("day_start_ms")
    checked = tuple(_trade_row(item) for item in trades)
    with localcontext(_POLICY_MONEY):
        cutoff = day_start_ms if day_start_ms >= reenable_baseline_ms else reenable_baseline_ms
        ordered = sorted(checked, key=lambda item: (item[0], -item[1]))
        running = 0
        peak = 0
        for closed_ms, net_r in ordered:
            if closed_ms < cutoff:
                continue
            kind = _classify_trade(net_r, min_r)
            if kind == "loss":
                running += 1
                if running > peak:
                    peak = running
            elif kind == "win":
                running = 0
        return peak


def _trade_row(item: object) -> tuple[int, Decimal]:
    """One ``(closed_ms, net_r)`` row.

    A tuple, a list, or a namedtuple of length 2 is accepted. ``str`` and
    ``bytes`` are the wrong shape and raise ``ValueError("trade_row")``. A
    non-finite ``net_r`` raises ``ValueError("net_r")``.
    """
    if isinstance(item, (str, bytes)) or not isinstance(item, Sequence):
        raise ValueError("trade_row")
    if len(item) != 2:
        raise ValueError("trade_row")
    closed_ms, net_r = item[0], item[1]
    if type(closed_ms) is not int:
        raise TypeError("closed_ms")
    if type(net_r) is not Decimal or not net_r.is_finite():
        raise ValueError("net_r")
    return closed_ms, net_r


def streak_locked(count: int, max_losses: int) -> bool:
    """True when ``count >= max_losses``. ``max_losses`` of 0 is off and never locks."""
    if type(count) is not int or type(max_losses) is not int:
        raise TypeError("streak")
    if count < 0 or max_losses < 0:
        raise ValueError("streak")
    if max_losses == 0:
        return False
    return count >= max_losses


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


def concurrency_blocks(held_slots: int, max_concurrent: int) -> bool:
    """Refuse when ``held_slots >= max_concurrent``. ``max_concurrent < 1`` is invalid."""
    if type(held_slots) is not int or type(max_concurrent) is not int:
        raise TypeError("held_slots")
    if held_slots < 0 or max_concurrent < 1:
        raise ValueError("held_slots")
    return held_slots >= max_concurrent


def group_blocks(
    open_positions: Sequence[tuple[str, str]],
    symbol: str,
    side: str,
    group_cap: int,
    same_side_cap: int,
    groups: Sequence[tuple[str, tuple[str, ...]]],
) -> bool:
    """Refuse when this group already holds ``min(group_cap, same_side_cap)`` on ``side``.

    The smaller cap wins inside the group. The cap is per group. The global
    ``quick_same_side_cap`` is a separate check the caller makes across groups.
    An unmapped ``symbol`` does not block here; the caller refuses it as
    ``unmapped_symbol``. Open positions on unmapped symbols are counted in no
    group. ``groups`` is required so an override is visible. Sides are
    ``long`` or ``short``.
    """
    if type(group_cap) is not int or type(same_side_cap) is not int:
        raise TypeError("group_cap")
    if group_cap < 1 or same_side_cap < 1:
        raise ValueError("group_cap")
    if type(side) is not str or side not in _SIDES:
        raise ValueError("side")
    mine = group_of(symbol, groups)
    if mine is None:
        return False
    limit = group_cap if group_cap < same_side_cap else same_side_cap
    count = 0
    for open_symbol, open_side in open_positions:
        if type(open_side) is not str or open_side not in _SIDES:
            raise ValueError("side")
        if open_side != side:
            continue
        if group_of(open_symbol, groups) == mine:
            count += 1
    return count >= limit


def evaluate(proposal: PolicyInput) -> PolicyDecision:
    """Decide one bot entry. The first matching reason in ``REFUSAL_ORDER`` wins.

    ``quick_fee_bps_per_side`` and ``quick_risk_pct`` are the caller's visible
    Quick-config values. This function does not load them. ``proposed_u`` must
    be positive. A negative, NaN, or infinite money input is ``policy_invalid``.
    A ``side`` other than ``long`` or ``short``, a negative
    ``reenable_baseline_ms``, and a baseline after ``now_ms`` are
    ``policy_invalid`` before the symbol check. A baseline equal to ``now_ms``
    is allowed. A future baseline must not drop today's losses.

    Any exception means refuse. ``ValueError``, ``TypeError``,
    ``ArithmeticError`` (including decimal errors), ``OverflowError``, and
    ``OSError`` return ``PolicyDecision(False, "policy_invalid")``. The
    warning is ``quick_policy_refused exc=`` plus the exception type name and
    does not include values. A failure inside that log still returns the refusal.
    """
    try:
        return _evaluate(proposal)
    except Exception as exc:
        decision = PolicyDecision(False, POLICY_INVALID, f"exc:{type(exc).__name__}")
        try:
            logger.warning("quick_policy_refused exc=%s", type(exc).__name__)
        except Exception:
            return decision
        return decision


def _money_invalid(value: object, *, require_positive: bool) -> bool:
    if type(value) is not Decimal or not value.is_finite():
        return True
    if require_positive:
        return value <= 0
    return value < 0


def _side_invalid(side: object) -> bool:
    return type(side) is not str or side not in _SIDES


def _baseline_invalid(value: object, now_ms: object) -> bool:
    """True when the baseline is not an int in ``0 .. now_ms`` inclusive."""
    if type(value) is not int or value < 0 or type(now_ms) is not int:
        return True
    return value > now_ms


def _evaluate(proposal: PolicyInput) -> PolicyDecision:
    if (
        _money_invalid(proposal.proposed_u, require_positive=True)
        or _money_invalid(proposal.gross_loss_u, require_positive=False)
        or _money_invalid(proposal.open_exposure_u, require_positive=False)
        or _money_invalid(proposal.risk_pct_frozen, require_positive=False)
        or _money_invalid(proposal.fee_bps_per_side, require_positive=False)
        or _side_invalid(proposal.side)
        or _baseline_invalid(proposal.reenable_baseline_ms, proposal.now_ms)
    ):
        return PolicyDecision(False, POLICY_INVALID, "money")
    reasons = validate_invariants(
        proposal.settings,
        proposal.risk_pct_frozen,
        proposal.fee_bps_per_side,
    )
    if reasons:
        return PolicyDecision(False, POLICY_INVALID, ",".join(reasons))
    if type(proposal.same_side_cap) is not int or proposal.same_side_cap < 1:
        return PolicyDecision(False, POLICY_INVALID, "same_side_cap")
    if group_of(proposal.symbol, proposal.settings.corr_groups) is None:
        return PolicyDecision(False, UNMAPPED_SYMBOL)
    if proposal.day_start_ms is None:
        start_ms = day_window(proposal.now_ms, proposal.settings.day_reset_time)[1]
    elif type(proposal.day_start_ms) is not int:
        return PolicyDecision(False, POLICY_INVALID, "day_start")
    else:
        start_ms = proposal.day_start_ms
    count = max_consecutive_losses(
        proposal.closed_trades,
        day_start_ms=start_ms,
        reenable_baseline_ms=proposal.reenable_baseline_ms,
        min_r=proposal.settings.streak_min_r,
    )
    if streak_locked(count, proposal.settings.max_consec_losses):
        return PolicyDecision(False, STREAK_LOCK)
    if concurrency_blocks(proposal.held_slots, proposal.settings.max_concurrent):
        return PolicyDecision(False, MAX_CONCURRENT)
    if group_blocks(
        proposal.open_positions,
        proposal.symbol,
        proposal.side,
        proposal.settings.group_same_dir_cap,
        proposal.same_side_cap,
        proposal.settings.corr_groups,
    ):
        return PolicyDecision(False, GROUP_CAP)
    limit = cap_u(proposal.settings, proposal.risk_pct_frozen)
    if day_cap_blocks(
        proposal.gross_loss_u,
        proposal.open_exposure_u,
        proposal.proposed_u,
        limit,
        proposal.settings.cap_tol_pct,
    ):
        return PolicyDecision(False, DAY_CAP)
    return PolicyDecision(True, "")
