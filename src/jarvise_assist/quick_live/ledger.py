"""Quick resource ledger.

Facts are the only persisted ledger state: plans, order refs, fills, and
funding rows. Exposure, slots, margin, cash, and the Main share are a pure
``project`` of those facts inside every deciding transaction. Admit, fill
ingest, and repair all call ``reconcile_symbol_in_tx``. Nothing is moved,
consumed, or released.

Exchange reads happen before ``BEGIN IMMEDIATE``. A refusal after the facts
are written rolls back only the ``decide`` savepoint (plan, lease, rate
cost). The bot-Quick day record and streak lock are written after that
rollback, still inside the outer transaction, so a refusal keeps them. A
client call or a database error rolls the whole transaction back.

``quick_ledger_shared_admission`` defaults to observe. Under observe this
module does not read Main reservations. Under enforced, held Main
reservations are added on top of the priced Main book before the headroom
numbers. A live admit fails closed in both modes (reason
``live_admission_unavailable``) before any read.

Policy numbers live in the inert registry. The literals below are not
thresholds: ``0`` empty sentinel, ``1`` unit step (one trade id, one read
page, one slot), ``60`` seconds per minute, ``100`` percent base, ``1000``
milliseconds per second (also the userTrades page length, a transport
batch), ``418`` and ``429`` HTTP limit statuses, ``-1003`` Binance
too-many-requests.

A live or still-settling generation re-reads user trades from that
generation's start, including an explicit ``0``. A flat generation stays in
that set until a reconcile has read it from that floor after
``quick_ledger_flat_settle_s`` and has recorded ``losses_complete``. Until
that record exists, the symbol stays in read-back. An active reference
conflict does not record ``losses_complete``. The symbol stays in read-back
after settlement too, so the account-wide refusal keeps running. A later flat
episode, after the intent leaves FLAT, starts a new window. A symbol with no
live or settling plan is not anchored on an older plan. A flat position with
no live plan and no unresolved attempt is a proven flat boundary: the trade
cursor is the next read, and the recent window is not summed again. A
first-seen symbol (no plan and no trade cursor) passes ``from_id=None``.
``from_id=0`` is never implied by a missing cursor.

Cooldown starts at ``quick_backoff_s`` and then multiplies the previous delay
(``cooldown_until_ms - updated_at_ms`` on that rate row) by
``quick_backoff_mult``, capped at ``quick_backoff_max_s``. When now is at
least ``quick_backoff_reset_s`` past the stored cooldown, the next delay
starts at ``quick_backoff_s`` again. The later of that delay and
``Retry-After`` wins. An existing later timer is not shortened. A 418 with no
``Retry-After`` bans for ``quick_ban_default_s`` and does not move
``updated_at_ms`` while a cooldown is stored. A window record does not move
``updated_at_ms`` while a cooldown or ban is stored.
``quick_ratelimit_refresh_min`` is minutes.
``quick_ledger_retry_max`` is the total number of pre-read plus lock attempts.
``1`` means no retry.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from jarvise_assist.quick_live.fence import (
    ACCEPTED_STATUSES,
    ENTRY_LEGS,
    TERMINAL_STATUSES,
    OutcomeView,
    load_inert_overrides,
)
from jarvise_assist.quick_live.paper_sim import (
    PaperClaim,
    apply_paper_claim_in_tx,
    evaluate_paper_claim_prelock,
)
from jarvise_assist.quick_live.repo import (
    Purpose,
    acquire_symbol_lease_in_tx,
    append_event_in_tx,
    attach_ref_in_tx,
    ingest_outcome_in_tx,
    insert_plan_in_tx,
    quick_symbol_busy_in_tx,
)
from jarvise_assist.quick_live.settings_inert import (
    inert_default,
    inert_int,
    inert_text,
    parse_inert_decimal,
    parse_stored_inert,
)
from jarvise_assist.shared_admission import main_hold_for_quick
from jarvise_ingest.db import transaction

# See the module docstring. Not policy thresholds.
_ALLOWED_LITERALS = frozenset({0, 1, 60, 100, 1000, 418, 429, -1003})
_ONE = 1
_MS_PER_S = 1000
_S_PER_MIN = 60
_PCT = 100
_HTTP_BAN = 418
_HTTP_TOO_MANY = 429
_CODE_TOO_MANY = -1003
_TRADE_PAGE_LEN = _MS_PER_S

_ALGO_PREFIX = "algo:"
_STREAMS = ("positions", "open_orders", "algo_orders", "trades", "income")
_USDT = "USDT"
_PEGGED = frozenset({"BNFCR", "USDC", "FDUSD", "BFUSD"})
_LEDGER_TX: ContextVar[bool] = ContextVar("quick_ledger_tx", default=False)
_ENTRY_LEGS = ENTRY_LEGS
_REDUCING_LEGS = frozenset({"sl", "tp1", "tp2", "close", "trim"})
_ALGO_LEGS = frozenset({"sl", "tp1", "tp2"})
_MAYBE_STATES = frozenset({"SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD", "TERMINAL"})
_DONE_STATES = frozenset({"TERMINAL", "ABORTED"})
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "SETTLE_PENDING"})
_BOTH = "BOTH"
# Algo statuses that mean the parent will not gain an execution child.
_ALGO_CHILDLESS_TERMINAL = frozenset({"CANCELED", "EXPIRED", "REJECTED"})
# Algo statuses that mean an execution child should already exist.
_ALGO_EXECUTED = frozenset({"FINISHED", "FILLED", "TRIGGERED", "TRIGGERING"})
_ChildFact = tuple[str, str, str, str, Mapping[str, Any] | None]

AlertHook = Callable[[str, dict[str, str]], None]


class LedgerIoError(RuntimeError):
    """A client read was attempted while a ledger transaction is open."""

    def __init__(self, method: str) -> None:
        self.method = method
        super().__init__(f"client call inside ledger transaction: {method}")


class _WatermarkConflict(Exception):
    """Stored watermarks moved between the pre-read and the write lock."""


class _PositionExcessPending(Exception):
    """A concurrent read saw more same-side position than its trades explain.

    The trades page may simply predate the position. Raised inside the ledger
    transaction so every effect of the incomplete read rolls back.

    ``evidence`` is set only for the one-time deferral of a same-side reduction
    (the position is lower than its trades say, and the newest trade predates
    the position). The guard-scoped caller rolls the fills back to its
    savepoint and stores exactly this evidence, nothing else. Without it the
    caller rolls everything back, as for the excess case.
    """

    def __init__(self, evidence: dict[str, object] | None = None) -> None:
        super().__init__("position_excess_pending")
        self.evidence = evidence


class _ClearNotReleased(Exception):
    """The ack was written but the symbol is still quarantined. Roll it back."""


class LedgerReader(Protocol):
    """Reads used before a ledger transaction. No signed writes.

    No adapter in this PR implements it against Binance. Callers inject a fake.
    ``user_trades`` ``qty`` is signed (buy positive, sell negative). ``from_id``
    is inclusive. ``limit`` is the page length. Pages run to the end.
    ``query_order`` and ``query_algo_order`` run only before ``BEGIN IMMEDIATE``.
    ``updateTime`` is a version stamp, never an age.

    An algo row carries ``algoId``, ``clientAlgoId``, ``reduceOnly``,
    ``closePosition``, ``algoStatus``, and ``actualOrderId``. A position carries
    ``positionSide`` (``BOTH`` is one-way). A trade may carry ``asset_price``
    for a non-stable commission.     An open order or opening algo may carry
    ``risk_u``. ``position_risk_u`` prices one symbol's open position and is
    called before the closing server-time sample.
    """

    def position_risk(self, *, symbol: str | None = None) -> list[Any]: ...

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]: ...

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False
    ) -> list[dict[str, Any]]: ...

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]: ...

    def query_order(
        self, *, symbol: str, orig_client_order_id: str | None = None, order_id: str | None = None
    ) -> dict[str, Any] | None: ...

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
    ) -> dict[str, Any] | None: ...

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]: ...

    def server_time_ms(self) -> int: ...

    def position_risk_u(self, symbol: str) -> str | None: ...


@dataclass(frozen=True)
class LedgerSettings:
    """Resolved ledger numbers. Defaults come from the inert registry."""

    snapshot_max_age_s: int
    retry_max: int
    snapshot_pair_retries: int
    shared_admission: str
    main_headroom_risk_u: int
    account_risk_cap_u: Decimal | None
    main_headroom_algo: int
    weight_budget_pct: int
    protect_reserve_pct: int
    rate_trust_mode: str
    backoff_s: int
    backoff_mult: int
    backoff_max_s: int
    backoff_reset_s: int
    ban_default_s: int
    ratelimit_refresh_min: int
    algo_cap: int
    algo_headroom: int
    db_busy_ms: int
    reconcile_max_symbols: int
    trade_pages_max: int
    qty_epsilon: Decimal
    unresolved_scope: str
    quarantine_mode: str
    quarantine_scope: str
    open_exposure: str
    resolve_retry_s: int
    funding_attribution: str
    hedge_mode_action: str
    algo_flag_missing_action: str
    plan_no_attempt_ttl_s: int
    flat_settle_s: int
    algo_parent_query_s: int
    parent_query_keep: int
    settle_known_ids_max: int
    reduction_alloc: str = "owner_first"


@dataclass(frozen=True)
class Proposal:
    """Caller-supplied bundle. Amounts are decimal strings. ``u`` is one unit of risk.

    ``risk_cap_u`` is the Quick day-check ceiling in U. The account ceiling is
    the hidden setting ``account_risk_cap_u``. ``qty`` and ``side`` describe the
    plan. They are not a second risk figure. ``slot`` must be ``0`` or ``1``;
    a live plan holds one slot, and a different count is refused.
    """

    intent_id: str
    u: str
    risk_cap_u: str
    risk: str = "0"
    margin: str = "0"
    slot: str = "0"
    algo_slot: str = "0"
    qty: str = "1"
    side: str = "long"


@dataclass(frozen=True)
class RateWindow:
    """One injected limit window. ``interval_s`` is never fetched live.

    ``limit_value`` is ``None`` only for a cooldown or ban hold when the
    exchange limit is not known yet. That row does not invent a limit.
    """

    scope: str
    scope_id: str
    kind: str
    interval_s: int
    limit_value: int | None
    used: int
    cost: int = 0


@dataclass(frozen=True)
class Fill:
    """Kept so older imports still load. Fills are read from the exchange, not passed in."""

    trade_id: int
    order_id: str
    realized_pnl: str
    commission: str
    commission_asset: str
    event_ts_ms: int
    risk: str = "0"
    margin: str = "0"
    slot: str = "0"
    algo_slot: str = "0"
    entry_fee_risk: str = "0"
    terminal: bool = False
    asset_price: str | None = None


@dataclass(frozen=True)
class Income:
    """One funding payment. Booked as its own realised row."""

    tran_id: str
    amount: str
    event_ts_ms: int
    symbol: str


@dataclass(frozen=True)
class LedgerResult:
    ok: bool
    reason: str
    epoch: int | None = None
    detail: str = ""
    # A guard read that failed after the position and order books were read
    # (trade pages): what the venue showed, for cleanup only, never for ownership.
    observed_qty: Decimal | None = None
    observed_side: str | None = None
    orders: tuple[dict[str, Any], ...] | None = None
    algos: tuple[dict[str, Any], ...] | None = None


@dataclass(frozen=True)
class _Trade:
    trade_id: int
    order_id: str
    qty: Decimal
    realized_pnl: str
    commission: str
    asset: str
    time_ms: int
    asset_price: str | None
    price: str | None


@dataclass(frozen=True)
class BoundRead:
    """One sandwich-bound symbol. ``server_ts`` is the clock before the read.

    ``trade_s`` is the highest trade id in the bound pair. ``version_ms`` is
    ``updateTime`` and is not an age.
    """

    symbol: str
    server_ts: int | None
    trade_s: int
    position_amt: Decimal
    trades: tuple[_Trade, ...]
    version_ms: int | None
    algos: tuple[Mapping[str, Any], ...] = ()
    concurrent: bool = False


@dataclass(frozen=True)
class _IncomeRow:
    tran_id: str
    amount: str
    time_ms: int
    symbol: str


@dataclass(frozen=True)
class _Snap:
    started_ms: int
    ended_ms: int
    bounds: dict[str, BoundRead]
    orders: tuple[Mapping[str, Any], ...]
    algos: tuple[Mapping[str, Any], ...]
    positions: tuple[Any, ...]
    incomes: tuple[_IncomeRow, ...]
    figures: dict[str, Decimal | None]
    children: tuple[_ChildFact, ...] = ()


@dataclass(frozen=True)
class _Bundle:
    qty: Decimal
    risk: Decimal
    margin: Decimal
    algo_slots: int
    cap: Decimal
    unit: Decimal
    side: str


@dataclass(frozen=True)
class IntentView:
    """One plan after projection. Phase is derived, never stored."""

    intent_id: str
    symbol: str
    side: str
    phase: str
    pending: bool
    hold: bool
    derived: bool
    latched: bool
    contradicted: bool
    external: bool
    overfill: bool
    ref_conflict: bool
    open_qty: Decimal
    signed_qty: Decimal
    exposure: Decimal
    margin: Decimal
    slot: int
    algo_slots: int


@dataclass(frozen=True)
class LedgerView:
    """Account projection. Amounts are Decimal. Exposure is in U."""

    intents: tuple[IntentView, ...]
    quick_open_qty: tuple[tuple[str, Decimal], ...]
    quick_exposure: Decimal
    quick_algo: int
    gross_loss_usdt: Decimal
    fee_incomplete: bool
    unresolved_symbols: frozenset[str]
    contradicted_symbols: frozenset[str]
    quick_orders: frozenset[tuple[str, str]]
    quick_algos: frozenset[tuple[str, str]]

    def open_qty(self, symbol: str) -> Decimal:
        for name, qty in self.quick_open_qty:
            if name == symbol:
                return qty
        return Decimal("0")


def _alert(alert: AlertHook | None, kind: str, op: str, reason: str | None = None) -> None:
    if alert is None:
        return
    payload = {"op": op}
    if reason is not None:
        payload["reason"] = reason
    alert(kind, payload)


def _guard(method: str) -> None:
    if _LEDGER_TX.get():
        raise LedgerIoError(method)


def guarded_call(reader: LedgerReader, method: str, /, **kwargs: Any) -> Any:
    """Call one reader method. Fails when a ledger transaction is open."""
    _guard(method)
    return getattr(reader, method)(**kwargs)


def assert_no_ledger_io(method: str, conn: sqlite3.Connection | None = None) -> None:
    """Raise ``LedgerIoError`` when a ledger transaction is open.

    Network code calls this before a socket and before a rate write so a
    request cannot run inside ``BEGIN IMMEDIATE``. A caller that began its
    own transaction is refused the same way as the ledger context.
    """
    _guard(method)
    if conn is not None and conn.in_transaction:
        raise LedgerIoError(method)


def _read(reader: LedgerReader, method: str, /, **kwargs: Any) -> Any:
    return guarded_call(reader, method, **kwargs)


@contextmanager
def _ledger_tx(conn: sqlite3.Connection, settings: LedgerSettings) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` with the ledger busy timeout. Sets the reader guard."""
    previous = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {int(settings.db_busy_ms)}")
    try:
        with transaction(conn):
            token = _LEDGER_TX.set(True)
            try:
                yield conn
            finally:
                _LEDGER_TX.reset(token)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(previous)}")


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except sqlite3.Error:
        return


def _int_setting(key: str, raw: Mapping[str, str]) -> int:
    if key not in raw:
        return inert_int(key)
    parsed = parse_stored_inert(key, raw[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _optional_decimal_setting(key: str, raw: Mapping[str, str]) -> Decimal | None:
    if key not in raw:
        return None
    parsed = parse_stored_inert(key, raw[key])
    if type(parsed) is not Decimal:
        raise ValueError(key)
    return parse_inert_decimal(key, parsed)


def _decimal_setting(key: str, raw: Mapping[str, str]) -> Decimal:
    if key not in raw:
        default = inert_default(key)
        if type(default) is not str:
            raise ValueError(key)
        return parse_inert_decimal(key, default)
    parsed = parse_stored_inert(key, raw[key])
    if type(parsed) is not Decimal:
        raise ValueError(key)
    return parsed


def _enum_setting(key: str, raw: Mapping[str, str]) -> str:
    if key not in raw:
        return inert_text(key)
    parsed = parse_stored_inert(key, raw[key])
    if type(parsed) is not str:
        raise ValueError(key)
    return parsed


def build_ledger_settings(overrides: Mapping[str, str] | None = None) -> LedgerSettings:
    """Registry defaults merged with override text. Bad text raises ValueError."""
    raw = overrides or {}
    for key, value in raw.items():
        parse_stored_inert(key, value)
    built = LedgerSettings(
        snapshot_max_age_s=_int_setting("quick_ledger_snapshot_max_age_s", raw),
        retry_max=_int_setting("quick_ledger_retry_max", raw),
        snapshot_pair_retries=_int_setting("quick_ledger_snapshot_pair_retries", raw),
        shared_admission=_enum_setting("quick_ledger_shared_admission", raw),
        main_headroom_risk_u=_int_setting("quick_main_headroom_risk_u", raw),
        account_risk_cap_u=_optional_decimal_setting("account_risk_cap_u", raw),
        main_headroom_algo=_int_setting("quick_main_headroom_algo", raw),
        weight_budget_pct=_int_setting("quick_weight_budget_pct", raw),
        protect_reserve_pct=_int_setting("quick_protect_reserve_pct", raw),
        rate_trust_mode=_enum_setting("quick_rate_trust_mode", raw),
        backoff_s=_int_setting("quick_backoff_s", raw),
        backoff_mult=_int_setting("quick_backoff_mult", raw),
        backoff_max_s=_int_setting("quick_backoff_max_s", raw),
        backoff_reset_s=_int_setting("quick_backoff_reset_s", raw),
        ban_default_s=_int_setting("quick_ban_default_s", raw),
        ratelimit_refresh_min=_int_setting("quick_ratelimit_refresh_min", raw),
        algo_cap=_int_setting("quick_algo_cap", raw),
        algo_headroom=_int_setting("quick_algo_headroom", raw),
        db_busy_ms=_int_setting("quick_db_busy_ms", raw),
        reconcile_max_symbols=_int_setting("quick_ledger_reconcile_max_symbols", raw),
        trade_pages_max=_int_setting("quick_ledger_trade_pages_max", raw),
        qty_epsilon=_decimal_setting("quick_ledger_qty_epsilon", raw),
        unresolved_scope=_enum_setting("quick_ledger_unresolved_scope", raw),
        quarantine_mode=_enum_setting("quick_ledger_quarantine_mode", raw),
        quarantine_scope=_enum_setting("quick_ledger_quarantine_scope", raw),
        open_exposure=_enum_setting("quick_ledger_open_exposure", raw),
        resolve_retry_s=_int_setting("quick_ledger_resolve_retry_s", raw),
        funding_attribution=_enum_setting("quick_ledger_funding_attribution", raw),
        hedge_mode_action=_enum_setting("quick_ledger_hedge_mode_action", raw),
        algo_flag_missing_action=_enum_setting("quick_ledger_algo_flag_missing_action", raw),
        plan_no_attempt_ttl_s=_int_setting("quick_ledger_plan_no_attempt_ttl_s", raw),
        flat_settle_s=_int_setting("quick_ledger_flat_settle_s", raw),
        algo_parent_query_s=_int_setting("quick_ledger_algo_parent_query_s", raw),
        parent_query_keep=_int_setting("quick_ledger_parent_query_keep", raw),
        settle_known_ids_max=_int_setting("quick_ledger_settle_known_ids_max", raw),
        reduction_alloc=_enum_setting("quick_reduction_alloc", raw),
    )
    if built.backoff_s > built.backoff_max_s:
        raise ValueError("quick_backoff_s")
    return built


def load_ledger_settings(conn: sqlite3.Connection | None = None) -> LedgerSettings:
    """Read ledger keys from the registry, then from overrides when ``conn`` is set.

    A bad stored value raises ``ValueError`` and is never replaced with the default.
    """
    overrides = load_inert_overrides(conn) if conn is not None else None
    return build_ledger_settings(overrides)


def resolve_ledger_settings(
    settings: LedgerSettings | None = None,
    conn: sqlite3.Connection | None = None,
) -> LedgerSettings:
    """Registry defaults, or a caller-supplied bundle.

    When ``settings`` is omitted and ``conn`` is set, stored overrides are merged in.
    A caller-supplied bundle is not overwritten by the table.
    """
    if settings is None:
        return load_ledger_settings(conn)
    return settings


def rate_refresh_after_ms(settings: LedgerSettings | None = None) -> int:
    """How long a caller may cache injected ``interval_s`` values. No live fetch.

    ``quick_ratelimit_refresh_min`` is minutes. The result is that many
    minutes in milliseconds.
    """
    resolved = settings if settings is not None else load_ledger_settings(None)
    return resolved.ratelimit_refresh_min * _S_PER_MIN * _MS_PER_S


def _venue(value: object) -> str:
    if type(value) is not str or value not in {"demo", "live", "paper"}:
        raise ValueError("venue")
    return value


def _text(value: object, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise ValueError(name)
    return value.strip()


def _symbol(value: object) -> str:
    return _text(value, "symbol").upper()


def _ms(value: object, name: str) -> int:
    if type(value) is not int:
        raise TypeError(name)
    return value


def _decimal(raw: object, *, signed: bool) -> Decimal | None:
    if type(raw) is not str:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    if not signed and value < 0:
        return None
    return value


def _text_amount(value: Decimal) -> str:
    return format(value, "f")


def _abs(value: Decimal) -> Decimal:
    if value < 0:
        return -value
    return value


def fee_signed(
    commission: Decimal,
    asset: str,
    asset_price: Decimal | None,
) -> tuple[Decimal, str | None]:
    """Copy of the fee sign rule. Negative means a cost.

    USDT and pegged stables are one-to-one. Another asset without a positive
    price returns an ``other`` tag and a zero fee. The private helper is not imported.
    """
    fee = abs(commission)
    name = asset.strip().upper()
    if fee != 0 and name == "":
        return Decimal("0"), "fee"
    if name == _USDT or name in _PEGGED:
        return -fee, None
    if name and fee != 0:
        if asset_price is not None and asset_price > 0:
            return -(fee * asset_price), None
        return Decimal("0"), f"{name}:{_text_amount(fee)}"
    return Decimal("0"), None


def net_trade_amount(
    realized_pnl: str,
    commission: str,
    commission_asset: str,
    asset_price: str | None = None,
) -> tuple[str | None, str | None]:
    """``realizedPnl + fee_signed``. ``(None, other)`` when the fee cannot be priced.

    Worked example: realizedPnl ``-10``, commission ``1`` USDT → amount ``-11``.
    """
    pnl = _decimal(realized_pnl, signed=True)
    fee = _decimal(commission, signed=True)
    if pnl is None or fee is None:
        return None, "fee"
    price: Decimal | None = None
    if asset_price is not None:
        price = _decimal(asset_price, signed=False)
        if price is None or price <= 0:
            price = None
    signed, other = fee_signed(fee, commission_asset, price)
    if other is not None:
        return None, other
    return _text_amount(pnl + signed), None


def _proposal_parts(proposal: Proposal) -> LedgerResult | _Bundle:
    unit = _decimal(proposal.u, signed=False)
    if unit is None or unit <= 0:
        return LedgerResult(False, "u")
    cap = _decimal(proposal.risk_cap_u, signed=False)
    if cap is None:
        return LedgerResult(False, "risk_cap")
    qty = _decimal(proposal.qty, signed=False)
    risk = _decimal(proposal.risk, signed=False)
    margin = _decimal(proposal.margin, signed=False)
    algo = _decimal(proposal.algo_slot, signed=False)
    slot = _decimal(proposal.slot, signed=False)
    if qty is None or qty <= 0 or risk is None or risk <= 0 or margin is None or algo is None or slot is None:
        return LedgerResult(False, "amount")
    if proposal.side not in {"long", "short"}:
        return LedgerResult(False, "amount")
    if algo != algo.to_integral_value():
        return LedgerResult(False, "amount")
    if slot != 0 and slot != 1:
        return LedgerResult(False, "amount")
    return _Bundle(qty, risk, margin, int(algo), cap, unit, proposal.side)


def _parse_trade(raw: Mapping[str, Any]) -> _Trade | None:
    trade_id = raw.get("id")
    if type(trade_id) is not int or trade_id < 0:
        return None
    qty = _decimal(str(raw.get("qty")), signed=True) if raw.get("qty") is not None else None
    if qty is None:
        return None
    order_id = str(raw.get("orderId") or raw.get("order_id") or "").strip()
    pnl = raw.get("realizedPnl", "0")
    commission = raw.get("commission", "0")
    if type(pnl) is not str or type(commission) is not str:
        return None
    asset = str(raw.get("commissionAsset") or "")
    when = raw.get("time", 0)
    if type(when) is not int:
        return None
    asset_price = raw.get("asset_price")
    price = raw.get("price")
    return _Trade(
        trade_id,
        order_id,
        qty,
        pnl,
        commission,
        asset,
        when,
        None if asset_price is None else str(asset_price),
        None if type(price) is not str else price,
    )


def _parse_incomes(rows: list[dict[str, Any]]) -> tuple[_IncomeRow, ...] | LedgerResult:
    found: list[_IncomeRow] = []
    for raw in rows:
        kind = str(raw.get("incomeType") or "")
        if kind != "FUNDING_FEE":
            continue
        tran = str(raw.get("tranId") or "").strip()
        amount = raw.get("income")
        when = raw.get("time")
        row_symbol = str(raw.get("symbol") or "").upper()
        if tran == "" or type(amount) is not str or type(when) is not int or row_symbol == "":
            return LedgerResult(False, "income_incomplete")
        if _decimal(amount, signed=True) is None:
            return LedgerResult(False, "income_incomplete")
        found.append(_IncomeRow(tran, amount, when, row_symbol))
    return tuple(found)


def _id_text(raw: object) -> str:
    if type(raw) is bool:
        return ""
    if type(raw) is int and raw > 0:
        return str(raw)
    if type(raw) is str:
        text = raw.strip()
        if text.startswith(_ALGO_PREFIX) or text == "" or text == "0":
            return ""
        if text.isascii() and text.isdigit():
            return text
    return ""


def _child_order_id(payload: Mapping[str, Any] | None) -> str:
    """Execution child id. Empty and ``0`` are not an order."""
    if payload is None:
        return ""
    return _id_text(payload.get("actualOrderId", payload.get("actual_order_id")))


def _order_symbol(order: Mapping[str, Any]) -> str:
    raw = order.get("symbol")
    if type(raw) is not str:
        return ""
    return raw.strip().upper()


def _bool_flag(order: Mapping[str, Any], key: str) -> bool | None:
    if key not in order or order.get(key) is None:
        return None
    raw = order[key]
    if type(raw) is bool:
        return raw
    if type(raw) is not str:
        return None
    text = raw.strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _reducing_order(order: Mapping[str, Any]) -> bool:
    """True when the order is explicitly reduce-only or close-position."""
    return _bool_flag(order, "reduceOnly") is True or _bool_flag(order, "closePosition") is True


def _algo_effect(order: Mapping[str, Any]) -> str:
    """``opening``, ``protective``, or ``ambiguous``.

    Protective only when ``reduceOnly`` or ``closePosition`` is explicitly true.
    Opening only when ``reduceOnly`` is false and ``closePosition`` is not true.
    A missing or unreadable flag is ambiguous (``main_unpriced``).
    """
    reduce_only = _bool_flag(order, "reduceOnly")
    close_pos = _bool_flag(order, "closePosition")
    if reduce_only is True or close_pos is True:
        return "protective"
    if reduce_only is False and close_pos is not True:
        return "opening"
    return "ambiguous"


def _position_side(position: Any) -> str:
    raw = getattr(position, "position_side", None)
    if raw is None and isinstance(position, Mapping):
        raw = position.get("positionSide", position.get("position_side"))
    if raw is None:
        return _BOTH
    text = str(raw).strip().upper()
    if text == "" or text == _BOTH:
        return _BOTH
    return text


def _position_amt(position: Any) -> Decimal:
    return Decimal(str(position.position_amt))


def _watermark_tuple(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> tuple[tuple[str, int | None, int | None, int | None], ...]:
    found: list[tuple[str, int | None, int | None, int | None]] = []
    for stream in _STREAMS:
        row = conn.execute(
            """
            SELECT server_ts, last_trade_id, applied_trade_id
            FROM assist_quick_ledger_watermark
            WHERE venue=? AND account_fp=? AND symbol=? AND stream=?
            """,
            (venue, account_fp, symbol, stream),
        ).fetchone()
        if row is None:
            found.append((stream, None, None, None))
        else:
            found.append((stream, row["server_ts"], row["last_trade_id"], row["applied_trade_id"]))
    return tuple(found)


def _last_known(marks: tuple[tuple[str, int | None, int | None, int | None], ...]) -> int:
    for stream, _server, last_trade, _applied in marks:
        if stream == "trades" and last_trade is not None:
            return int(last_trade)
    return 0


def _read_from_id(last_known: int, generation_start: int | None) -> int | None:
    """Inclusive userTrades cursor.

    A live or settling generation re-reads from its start, and ``0`` is passed
    explicitly. With no such generation, a stored cursor is the next read.
    A first-seen symbol (no plan, no cursor) passes ``None``.
    A missing cursor never becomes ``from_id=0``.
    """
    if generation_start is not None:
        return generation_start
    if last_known == 0:
        return None
    return last_known


@dataclass
class _Episode:
    """One intent's latest flat episode. One query feeds every caller."""

    seen_ms: int | None = None
    complete: bool = False
    left: bool = False


def _episodes(conn: sqlite3.Connection, venue: str) -> dict[str, _Episode]:
    """Latest flat episode per intent. One scan, no per-intent follow-up."""
    rows = conn.execute(
        """
        SELECT intent_id, created_at_ms, detail_json
        FROM assist_quick_event
        WHERE kind='generation_flat' AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    found: dict[str, _Episode] = {}
    for row in rows:
        if row["intent_id"] is None:
            continue
        intent_id = str(row["intent_id"])
        episode = found.setdefault(intent_id, _Episode())
        op = _event_detail(row["detail_json"]).get("op")
        if op in {None, "flat_seen"}:
            episode.seen_ms = int(row["created_at_ms"])
            episode.complete = False
            episode.left = False
        elif op == "flat_left":
            episode.left = True
            episode.complete = False
        elif op == "losses_complete":
            episode.complete = True
            episode.left = False
    return found


def _settling(phase: str, intent_id: str, episodes: Mapping[str, _Episode]) -> bool:
    """True until this flat episode has ``losses_complete``.

    A flat intent with no episode yet stays in read-back. ``losses_complete``
    from an earlier episode does not close a new one.
    """
    if phase != "FLAT":
        return False
    episode = episodes.get(intent_id)
    if episode is None:
        return True
    return not episode.complete or episode.left


def _generation_floors(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: LedgerSettings,
    *,
    now_ms: int | None,
) -> dict[str, int | None]:
    """Earliest live or still-settling ``generation_start`` on each symbol.

    A flat generation with ``losses_complete`` is not an anchor. A symbol
    with no live or settling plan gets ``None``.
    """
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    episodes = _episodes(conn, venue)
    active = {
        item.intent_id
        for item in view.intents
        if item.phase != "FLAT" or _settling(item.phase, item.intent_id, episodes)
    }
    floors: dict[str, int | None] = {symbol: None for symbol in symbols}
    if not symbols:
        return floors
    wanted = set(symbols)
    rows = conn.execute(
        """
        SELECT intent_id, symbol, generation_start_trade_id
        FROM assist_quick_intent_plan
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    for row in rows:
        symbol = str(row["symbol"])
        if symbol not in wanted or str(row["intent_id"]) not in active:
            continue
        if row["generation_start_trade_id"] is None:
            continue
        start = int(row["generation_start_trade_id"])
        current = floors[symbol]
        floors[symbol] = start if current is None else min(current, start)
    return floors


def _read_pages(
    reader: LedgerReader,
    *,
    symbol: str,
    from_id: int | None,
    max_pages: int,
) -> tuple[_Trade, ...] | LedgerResult:
    """One inclusive walk. A full last page means the walk is incomplete."""
    collected: list[_Trade] = []
    seen: set[int] = set()
    cursor = from_id
    used = 0
    while used < max_pages:
        _guard("user_trades")
        batch = list(reader.user_trades(symbol=symbol, from_id=cursor, limit=_TRADE_PAGE_LEN))
        used += _ONE
        highest: int | None = None
        for raw in batch:
            trade = _parse_trade(raw)
            if trade is None:
                return LedgerResult(False, "trade")
            if trade.trade_id in seen:
                continue
            seen.add(trade.trade_id)
            collected.append(trade)
            if highest is None or trade.trade_id > highest:
                highest = trade.trade_id
        if len(batch) < _TRADE_PAGE_LEN:
            collected.sort(key=lambda item: item.trade_id)
            return tuple(collected)
        if highest is None:
            collected.sort(key=lambda item: item.trade_id)
            return tuple(collected)
        nxt = highest + _ONE
        if cursor is not None and nxt <= cursor:
            collected.sort(key=lambda item: item.trade_id)
            return tuple(collected)
        cursor = nxt
    return LedgerResult(False, "truncated")


def _bind_symbol(
    reader: LedgerReader,
    *,
    symbol: str,
    retries: int,
    last_known: int,
    generation_start: int | None,
    max_pages: int,
) -> BoundRead | LedgerResult:
    """Sandwich read. The after leg uses the before id even when that id is zero."""
    for _round in range(retries):
        before = _read_pages(
            reader,
            symbol=symbol,
            from_id=_read_from_id(last_known, generation_start),
            max_pages=max_pages,
        )
        if isinstance(before, LedgerResult):
            return before
        trade_before = max(trade.trade_id for trade in before) if before else last_known
        _guard("position_risk")
        positions = reader.position_risk(symbol=symbol)
        after = _read_pages(reader, symbol=symbol, from_id=trade_before, max_pages=max_pages)
        if isinstance(after, LedgerResult):
            return after
        trade_after = max(trade.trade_id for trade in after) if after else trade_before
        if trade_after != trade_before:
            continue
        scoped = [row for row in positions if str(row.symbol).upper() == symbol]
        if not scoped:
            amt = Decimal("0")
            version_ms = None
        else:
            amt = Decimal("0")
            version_ms = None
            missing_time = False
            for position in scoped:
                amt += _position_amt(position)
                stamp = position.update_time_ms
                if stamp is None or type(stamp) is not int:
                    missing_time = True
                    continue
                if version_ms is None or stamp > version_ms:
                    version_ms = stamp
            if missing_time:
                return LedgerResult(False, "snapshot_time")
        return BoundRead(symbol, None, trade_before, amt, before, version_ms)
    return LedgerResult(False, "snapshot_unbound")


def _figures(reader: LedgerReader, positions: tuple[Any, ...]) -> dict[str, Decimal | None]:
    found: dict[str, Decimal | None] = {}
    for position in positions:
        name = str(position.symbol).upper()
        if name in found:
            continue
        _guard("position_risk_u")
        raw = reader.position_risk_u(name)
        if raw is None:
            found[name] = None
        else:
            found[name] = _decimal(str(raw), signed=False)
    return found


def _account_version(snap: _Snap, symbol: str) -> tuple[bool, int | None]:
    """``(comparable, updateTime)`` for the account read of one symbol.

    No row is a flat version of ``None``. A row without ``updateTime`` is not
    comparable. Several rows use the newest stamp.
    """
    version: int | None = None
    saw = False
    for position in snap.positions:
        if str(position.symbol).upper() != symbol:
            continue
        saw = True
        stamp = position.update_time_ms
        if stamp is None or type(stamp) is not int:
            return False, None
        if version is None or stamp > version:
            version = stamp
    if not saw:
        return True, None
    return True, version


def _position_gaps(snap: _Snap, symbols: tuple[str, ...]) -> set[str]:
    """Symbols whose bound position and later account position disagree.

    Quantity and ``updateTime`` both have to match. An equal quantity with a
    newer version is a close and reopen, not the same position.
    """
    found: set[str] = set()
    for symbol in symbols:
        bound = snap.bounds.get(symbol)
        if bound is None or bound.position_amt != _account_position(snap, symbol):
            found.add(symbol)
            continue
        comparable, version = _account_version(snap, symbol)
        if not comparable or version != bound.version_ms:
            found.add(symbol)
    return found


def _read_account(
    reader: LedgerReader,
    settings: LedgerSettings,
    *,
    symbols: tuple[str, ...],
    marks: Mapping[str, tuple[tuple[str, int | None, int | None, int | None], ...]],
    floors: Mapping[str, int | None],
    check_age: bool,
    include_income: bool,
    resolve_children: Callable[[dict[str, BoundRead]], tuple[_ChildFact, ...] | LedgerResult] | None = None,
) -> _Snap | LedgerResult:
    """Clock, then every symbol, then the account lists. No transaction.

    Algo-child lookup runs after the bound trades and before the closing
    clock sample, so a stop that triggers during the position read is inside
    the snapshot-age window.
    """
    _guard("server_time_ms")
    started = reader.server_time_ms()
    if type(started) is not int:
        raise TypeError("server_time_ms")
    bounds: dict[str, BoundRead] = {}
    for symbol in symbols:
        bound = _bind_symbol(
            reader,
            symbol=symbol,
            retries=settings.snapshot_pair_retries,
            last_known=_last_known(marks[symbol]),
            generation_start=floors.get(symbol),
            max_pages=settings.trade_pages_max,
        )
        if isinstance(bound, LedgerResult):
            return bound
        bounds[symbol] = bound
    _guard("open_orders")
    orders = tuple(reader.open_orders(symbol=None, strict=True))
    _guard("open_algo_orders")
    algos = tuple(reader.open_algo_orders(symbol=None, strict=True))
    incomes: tuple[_IncomeRow, ...] = ()
    if include_income:
        _guard("income")
        parsed = _parse_incomes(list(reader.income(symbol=None)))
        if isinstance(parsed, LedgerResult):
            return parsed
        incomes = parsed
    _guard("position_risk")
    positions = tuple(reader.position_risk(symbol=None))
    children: tuple[_ChildFact, ...] = ()
    if resolve_children is not None:
        resolved_children = resolve_children(bounds)
        if isinstance(resolved_children, LedgerResult):
            return resolved_children
        children = resolved_children
    figures = _figures(reader, positions)
    _guard("server_time_ms")
    ended = reader.server_time_ms()
    if type(ended) is not int:
        raise TypeError("server_time_ms")
    if check_age and ended - started > settings.snapshot_max_age_s * _MS_PER_S:
        return LedgerResult(False, "snapshot_age")
    for symbol, bound in bounds.items():
        bounds[symbol] = BoundRead(
            bound.symbol,
            started,
            bound.trade_s,
            bound.position_amt,
            bound.trades,
            bound.version_ms,
            algos,
        )
    return _Snap(started, ended, bounds, orders, algos, positions, incomes, figures, children)


def _entry_cap(limit_value: int, settings: LedgerSettings) -> int:
    """Entries may use ``(100 - protect)%`` of the Quick weight budget."""
    quick_budget = limit_value * settings.weight_budget_pct // _PCT
    keep = _PCT - settings.protect_reserve_pct
    return quick_budget * keep // _PCT


def _check_window(window: RateWindow, *, allow_missing_limit: bool = False) -> None:
    if window.scope not in {"ip", "account"}:
        raise ValueError("scope")
    if window.kind not in {"ip_weight", "account_orders"}:
        raise ValueError("kind")
    if type(window.interval_s) is not int or window.interval_s <= 0:
        raise ValueError("interval_s")
    if window.limit_value is None:
        if not allow_missing_limit:
            raise ValueError("limit_value")
    elif type(window.limit_value) is not int or window.limit_value <= 0:
        raise ValueError("limit_value")
    if type(window.used) is not int or window.used < 0:
        raise ValueError("used")
    if type(window.cost) is not int or window.cost < 0:
        raise ValueError("cost")
    _text(window.scope_id, "scope_id")


def _aligned_window_start(now_ms: int, interval_s: int) -> int:
    """Start of the exchange window that contains ``now_ms``. Clock-aligned."""
    span = interval_s * _MS_PER_S
    if span <= 0:
        return now_ms
    return now_ms - (now_ms % span)


def _rate_row(conn: sqlite3.Connection, venue: str, window: RateWindow) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT used, limit_value, window_start_ms, cooldown_until_ms, ban_until_ms, updated_at_ms
        FROM assist_quick_rate_state
        WHERE venue=? AND scope=? AND scope_id=? AND kind=? AND interval_s=?
        """,
        (venue, window.scope, window.scope_id, window.kind, window.interval_s),
    ).fetchone()


def _window_used(row: sqlite3.Row | None, window: RateWindow, now_ms: int) -> tuple[int, int]:
    """Header ``used`` inside one exchange window. A newer window replaces it.

    The header is the exchange's count for the current aligned window. A
    higher stored count from the previous window is not kept.
    """
    header_start = _aligned_window_start(now_ms, window.interval_s)
    if row is None or row["window_start_ms"] is None:
        return window.used, header_start
    start = int(row["window_start_ms"])
    if header_start > start or now_ms - start >= window.interval_s * _MS_PER_S:
        return window.used, header_start
    stored = int(row["used"])
    return stored if stored > window.used else window.used, start


def rate_block_reason(conn: sqlite3.Connection, venue: str, now_ms: int) -> str | None:
    """``rate_ban`` or ``rate_cooldown`` when any row for the venue is still hot.

    A ban wins when one row is banned and another row is only in cooldown.
    """
    row = conn.execute(
        """
        SELECT
            MAX(CASE WHEN ban_until_ms > ? THEN ban_until_ms END) AS ban_until_ms,
            MAX(CASE WHEN cooldown_until_ms > ? THEN cooldown_until_ms END) AS cooldown_until_ms
        FROM assist_quick_rate_state
        WHERE venue=?
        """,
        (now_ms, now_ms, venue),
    ).fetchone()
    if row is None or (row["ban_until_ms"] is None and row["cooldown_until_ms"] is None):
        return None
    if row["ban_until_ms"] is not None:
        return "rate_ban"
    return "rate_cooldown"


def dispatch_blocked(conn: sqlite3.Connection, venue: str, now_ms: int) -> bool:
    """True when a 418 ban is still in force for the venue. No network."""
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_rate_state
        WHERE venue=? AND ban_until_ms IS NOT NULL AND ban_until_ms > ?
        LIMIT 1
        """,
        (venue, now_ms),
    ).fetchone()
    return row is not None


def _save_rate(
    conn: sqlite3.Connection,
    venue: str,
    window: RateWindow,
    *,
    used: int,
    start_ms: int,
    now_ms: int,
    cooldown_until_ms: int | None,
    ban_until_ms: int | None,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_rate_state (
            venue, scope, scope_id, kind, interval_s, used, limit_value,
            window_start_ms, cooldown_until_ms, ban_until_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(venue, scope, scope_id, kind, interval_s) DO UPDATE SET
            used=excluded.used,
            limit_value=excluded.limit_value,
            window_start_ms=excluded.window_start_ms,
            cooldown_until_ms=excluded.cooldown_until_ms,
            ban_until_ms=excluded.ban_until_ms,
            updated_at_ms=excluded.updated_at_ms
        """,
        (
            venue,
            window.scope,
            window.scope_id,
            window.kind,
            window.interval_s,
            used,
            window.limit_value,
            start_ms,
            cooldown_until_ms,
            ban_until_ms,
            now_ms,
        ),
    )


def _budget_block(
    conn: sqlite3.Connection,
    venue: str,
    windows: tuple[RateWindow, ...],
    settings: LedgerSettings,
    now_ms: int,
) -> str | None:
    if settings.rate_trust_mode != "enforce":
        return None
    for window in windows:
        if type(window.limit_value) is not int:
            continue
        used, _start = _window_used(_rate_row(conn, venue, window), window, now_ms)
        if used + window.cost > _entry_cap(window.limit_value, settings):
            return "rate_budget"
    return None


def _record_windows(
    conn: sqlite3.Connection,
    venue: str,
    windows: tuple[RateWindow, ...],
    now_ms: int,
    *,
    add_cost: bool,
) -> None:
    for window in windows:
        row = _rate_row(conn, venue, window)
        used, start = _window_used(row, window, now_ms)
        if add_cost:
            used += window.cost
        cooldown = None if row is None else row["cooldown_until_ms"]
        ban = None if row is None else row["ban_until_ms"]
        stamp = now_ms
        if row is not None and (cooldown is not None or ban is not None):
            stamp = int(row["updated_at_ms"])
        _save_rate(
            conn,
            venue,
            window,
            used=used,
            start_ms=start,
            now_ms=stamp,
            cooldown_until_ms=None if cooldown is None else int(cooldown),
            ban_until_ms=None if ban is None else int(ban),
        )


def _previous_delay_ms(row: sqlite3.Row | None) -> int | None:
    """Last cooldown length, from ``cooldown_until_ms - updated_at_ms``."""
    if row is None or row["cooldown_until_ms"] is None:
        return None
    until = int(row["cooldown_until_ms"])
    updated = int(row["updated_at_ms"])
    if until <= updated:
        return None
    return until - updated


def _retry_after_ms(retry_after_s: int | None) -> int | None:
    if retry_after_s is None:
        return None
    if type(retry_after_s) is not int or retry_after_s < 0:
        raise ValueError("retry_after_s")
    return retry_after_s * _MS_PER_S


def _cooldown_is_quiet(row: sqlite3.Row | None, now_ms: int, reset_s: int) -> bool:
    """True when ``now_ms`` is at least ``reset_s`` past the stored cooldown."""
    if row is None or row["cooldown_until_ms"] is None:
        return False
    until = int(row["cooldown_until_ms"])
    return now_ms - until >= reset_s * _MS_PER_S


def _limit_delay_ms(
    settings: LedgerSettings,
    row: sqlite3.Row | None,
    *,
    ban: bool,
    retry_after_s: int | None,
    now_ms: int,
) -> int:
    """Cooldown escalates from the stored delay. A quiet gap starts it again.

    A 418 with no header uses the ban default and does not read this ladder.
    """
    if ban:
        delay = settings.ban_default_s * _MS_PER_S
    else:
        previous = _previous_delay_ms(row)
        if previous is None or _cooldown_is_quiet(row, now_ms, settings.backoff_reset_s):
            delay = settings.backoff_s * _MS_PER_S
        else:
            delay = previous * settings.backoff_mult
        cap = settings.backoff_max_s * _MS_PER_S
        if delay > cap:
            delay = cap
    header = _retry_after_ms(retry_after_s)
    if header is not None and header > delay:
        return header
    return delay


def _keep_known_limit(window: RateWindow, row: sqlite3.Row | None) -> RateWindow:
    """A hold with no limit must not wipe a limit the ledger already stored."""
    if window.limit_value is not None or row is None or row["limit_value"] is None:
        return window
    return replace(window, limit_value=int(row["limit_value"]))


def exchange_limit_until_ms(
    conn: sqlite3.Connection | None,
    *,
    venue: str,
    now_ms: int,
    window: RateWindow,
    ban: bool,
    retry_after_s: int | None,
    settings: LedgerSettings | None = None,
) -> int:
    """The until-time ``apply_exchange_limit`` would store. Does not write."""
    resolved = resolve_ledger_settings(settings, conn)
    wall = _ms(now_ms, "now_ms")
    row = None
    if conn is not None:
        try:
            row = _rate_row(conn, _venue(venue), window)
        except sqlite3.Error:
            row = None
    delay = _limit_delay_ms(resolved, row, ban=ban, retry_after_s=retry_after_s, now_ms=wall)
    return wall + delay


def apply_exchange_limit(
    conn: sqlite3.Connection,
    *,
    venue: str,
    now_ms: int,
    windows: tuple[RateWindow, ...],
    http_status: int | None = None,
    code: int | None = None,
    retry_after_s: int | None = None,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Record a 429, -1003, or 418 on each given window. 418 alerts once and bans dispatch."""
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    wall = _ms(now_ms, "now_ms")
    banned = http_status == _HTTP_BAN
    limited = http_status == _HTTP_TOO_MANY or code == _CODE_TOO_MANY
    if not banned and not limited:
        return LedgerResult(False, "not_limited")
    if not windows:
        raise ValueError("windows")
    for window in windows:
        _check_window(window, allow_missing_limit=True)
    try:
        with _ledger_tx(conn, resolved):
            for window in windows:
                row = _rate_row(conn, venue_s, window)
                delay = _limit_delay_ms(resolved, row, ban=banned, retry_after_s=retry_after_s, now_ms=wall)
                until = wall + delay
                used, start = _window_used(row, window, wall)
                window = _keep_known_limit(window, row)
                cooldown = None if row is None else row["cooldown_until_ms"]
                ban = None if row is None else row["ban_until_ms"]
                stamp = wall
                if banned and row is not None and cooldown is not None:
                    stamp = int(row["updated_at_ms"])
                if banned:
                    ban_until = until
                    if ban is not None and int(ban) > ban_until:
                        ban_until = int(ban)
                    ban = ban_until
                else:
                    cool_until = until
                    if cooldown is not None and int(cooldown) > cool_until:
                        cool_until = int(cooldown)
                    cooldown = cool_until
                _save_rate(
                    conn,
                    venue_s,
                    window,
                    used=used,
                    start_ms=start,
                    now_ms=stamp,
                    cooldown_until_ms=None if cooldown is None else int(cooldown),
                    ban_until_ms=None if ban is None else int(ban),
                )
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    if banned:
        _alert(alert, "ban", "rate")
    return LedgerResult(True, "recorded")


def record_rate_observation(
    conn: sqlite3.Connection,
    *,
    venue: str,
    now_ms: int,
    windows: tuple[RateWindow, ...],
    http_status: int | None = None,
    code: int | None = None,
    retry_after_s: int | None = None,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Record weight and order-count headers, or a 429 / -1003 / 418.

    Header ``used`` is absolute (``add_cost`` stays off). A 418 or 429 uses
    ``apply_exchange_limit``. No network, and no write while a ledger
    transaction is already open. An empty non-limit observation is a no-op.
    """
    assert_no_ledger_io("record_rate_observation", conn)
    banned = http_status == _HTTP_BAN
    limited = http_status == _HTTP_TOO_MANY or code == _CODE_TOO_MANY
    if not windows and not banned and not limited:
        return LedgerResult(True, "empty")
    if banned or limited:
        if not windows:
            return LedgerResult(False, "no_window")
        return apply_exchange_limit(
            conn,
            venue=venue,
            now_ms=now_ms,
            windows=windows,
            http_status=http_status,
            code=code,
            retry_after_s=retry_after_s,
            alert=alert,
            settings=settings,
        )
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    wall = _ms(now_ms, "now_ms")
    for window in windows:
        _check_window(window)
    try:
        with _ledger_tx(conn, resolved):
            _record_windows(conn, venue_s, windows, wall, add_cost=False)
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(True, "recorded")


def _maybe_sent(row: sqlite3.Row) -> bool:
    if str(row["leg"]) in {"cancel", "margin", "leverage"} or str(row["state"]) == "ABORTED":
        return False
    if row["terminal_outcome"] == "REJECTED":
        return False
    if row["dispatch_signed_ts_ms"] is not None or int(row["planned_used"]) != 0:
        return True
    return str(row["state"]) in _MAYBE_STATES


def _split_stored_id(stored: object) -> tuple[str, str] | None:
    if stored is None:
        return None
    text = str(stored).strip()
    if text.startswith(_ALGO_PREFIX):
        bare = text[len(_ALGO_PREFIX) :]
        kind = "algo"
    else:
        bare = text
        kind = "regular"
    if bare == "" or not bare.isascii() or not bare.isdigit():
        return None
    return kind, bare


def _backfill_refs(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, now_ms: int) -> None:
    rows = conn.execute(
        """
        SELECT attempt_id, intent_id, exchange_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND exchange_order_id IS NOT NULL AND TRIM(exchange_order_id) != ''
          AND NOT EXISTS (
              SELECT 1 FROM assist_quick_order_ref AS ref
              WHERE ref.attempt_id = assist_quick_attempt.attempt_id
          )
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    for row in rows:
        parsed = _split_stored_id(row["exchange_order_id"])
        if parsed is None:
            continue
        kind, bare = parsed
        role = "adopted" if str(row["attempt_id"]).startswith("adopt-") else "created"
        attach_ref_in_tx(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            kind=kind,
            exchange_id=bare,
            attempt_id=str(row["attempt_id"]),
            intent_id=str(row["intent_id"]),
            role=role,
            now_ms=now_ms,
        )


def _insert_fill(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    trade: _Trade,
    now_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
            realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
            intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)
        ON CONFLICT(venue, account_fp, symbol, trade_id) DO NOTHING
        """,
        (
            venue,
            account_fp,
            symbol,
            trade.trade_id,
            trade.order_id,
            _text_amount(trade.qty),
            trade.price,
            trade.realized_pnl,
            trade.commission,
            trade.asset,
            trade.asset_price,
            trade.time_ms,
            now_ms,
        ),
    )
    if trade.asset_price is None:
        return
    conn.execute(
        """
        UPDATE assist_quick_fill
        SET asset_price=?
        WHERE venue=? AND account_fp=? AND symbol=? AND trade_id=?
          AND asset_price IS NULL
        """,
        (trade.asset_price, venue, account_fp, symbol, trade.trade_id),
    )


def attribute_in_tx(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> None:
    """Set intent, attempt, and leg on fills a regular order ref owns.

    Algo ids never match a fill. A client id is not read. Attribution only
    fills a NULL. The caller holds the transaction.
    """
    if not conn.in_transaction:
        raise RuntimeError("attribute_in_tx requires an open transaction")
    rows = conn.execute(
        """
        SELECT fill.trade_id AS trade_id, ref.intent_id AS intent_id,
               ref.attempt_id AS attempt_id, attempt.leg AS leg
        FROM assist_quick_fill AS fill
        JOIN assist_quick_order_ref AS ref
          ON ref.venue = fill.venue AND ref.account_fp = fill.account_fp
         AND ref.symbol = fill.symbol AND ref.kind = 'regular'
         AND ref.exchange_id = fill.order_id
        JOIN assist_quick_intent_plan AS plan ON plan.intent_id = ref.intent_id
        JOIN assist_quick_attempt AS attempt ON attempt.attempt_id = ref.attempt_id
        WHERE fill.venue=? AND fill.account_fp=? AND fill.symbol=?
          AND fill.intent_id IS NULL
          AND fill.trade_id > plan.generation_start_trade_id
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    for row in rows:
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id=?, attempt_id=?, leg=?
            WHERE venue=? AND account_fp=? AND symbol=? AND trade_id=?
              AND intent_id IS NULL
            """,
            (
                str(row["intent_id"]),
                str(row["attempt_id"]),
                str(row["leg"]),
                venue,
                account_fp,
                symbol,
                int(row["trade_id"]),
            ),
        )


def _attach_children(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    algos: tuple[Mapping[str, Any], ...],
    now_ms: int,
) -> None:
    for algo in algos:
        if _order_symbol(algo) != symbol:
            continue
        algo_id = _id_text(algo.get("algoId", algo.get("algo_id")))
        actual = _child_order_id(algo)
        if algo_id == "" or actual == "":
            continue
        parent = conn.execute(
            """
            SELECT attempt_id, intent_id FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND symbol=? AND kind='algo' AND exchange_id=?
            """,
            (venue, account_fp, symbol, algo_id),
        ).fetchone()
        if parent is None:
            continue
        owned = conn.execute(
            """
            SELECT 1 FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND symbol=? AND role='algo_child'
              AND parent_exchange_id=? AND attempt_id=?
            """,
            (venue, account_fp, symbol, algo_id, str(parent["attempt_id"])),
        ).fetchone()
        if owned is not None:
            continue
        attach_ref_in_tx(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            kind="regular",
            exchange_id=actual,
            attempt_id=str(parent["attempt_id"]),
            intent_id=str(parent["intent_id"]),
            role="algo_child",
            now_ms=now_ms,
            parent_exchange_id=algo_id,
        )


def _note_watermark(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    stream: str,
    server_ts: int | None,
    last_trade_id: int | None,
    now_ms: int,
) -> None:
    """Advance the cursor. ``applied_trade_id`` is not a skip rule and is left as stored."""
    current = conn.execute(
        """
        SELECT server_ts, last_trade_id, applied_trade_id
        FROM assist_quick_ledger_watermark
        WHERE venue=? AND account_fp=? AND symbol=? AND stream=?
        """,
        (venue, account_fp, symbol, stream),
    ).fetchone()
    applied = None if current is None else current["applied_trade_id"]
    if current is not None and current["server_ts"] is not None and server_ts is not None:
        if int(current["server_ts"]) > server_ts:
            server_ts = int(current["server_ts"])
    if current is not None and current["last_trade_id"] is not None:
        stored = int(current["last_trade_id"])
        if last_trade_id is None or stored > last_trade_id:
            last_trade_id = stored
    conn.execute(
        """
        INSERT INTO assist_quick_ledger_watermark (
            venue, account_fp, symbol, stream, server_ts, last_trade_id,
            applied_trade_id, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET
            server_ts=excluded.server_ts,
            last_trade_id=excluded.last_trade_id,
            applied_trade_id=excluded.applied_trade_id,
            updated_at_ms=excluded.updated_at_ms
        """,
        (venue, account_fp, symbol, stream, server_ts, last_trade_id, applied, now_ms),
    )


def _stored_qty(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    *,
    start: int | None,
    end: int,
) -> Decimal:
    if start is None:
        rows = conn.execute(
            """
            SELECT qty_signed FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=? AND trade_id<=?
            """,
            (venue, account_fp, symbol, end),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT qty_signed FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=? AND trade_id>? AND trade_id<=?
            """,
            (venue, account_fp, symbol, start, end),
        ).fetchall()
    total = Decimal("0")
    for row in rows:
        total += Decimal(str(row["qty_signed"]))
    return total


POSITION_REDUCTION_PENDING_OP = "position_reduction_pending"


def _qty_text(value: Decimal) -> str:
    return "0" if value == 0 else format(value.normalize(), "f")


def _reduction_deferral(
    conn: sqlite3.Connection,
    bound: BoundRead,
    *,
    venue: str,
    account_fp: str,
    total: Decimal,
    plan_start: int | None,
    eps: Decimal,
) -> dict[str, object] | None:
    """Evidence to store when this read is the first of an identical reduction mismatch.

    Applies to a concurrent read only: the stored trades sum to more absolute
    quantity than the position, on the same side or with the position flat,
    and the newest stored trade event is older than the position observation
    (venue ``updateTime`` for an open position, the server clock for a flat or
    absent one). Returns ``None`` when the read is an ordinary mismatch: not a
    reduction, no comparable times, a newer trade, or the identical facts were
    already deferred once. Runs inside the write transaction, so the lookup and
    the later evidence write cannot interleave with another writer. Times of
    observation are not part of the identity, so a moving flat observation
    time cannot renew the deferral.
    """
    position = bound.position_amt
    if _abs(total) - _abs(position) <= eps:
        return None
    if position != 0 and (total > 0) != (position > 0):
        return None
    flat = position == 0
    observed = bound.server_ts if flat or bound.version_ms is None else bound.version_ms
    if observed is None:
        return None
    clause = "trade_id>? AND " if plan_start is not None else ""
    args: tuple[object, ...] = (venue, account_fp, bound.symbol)
    if plan_start is not None:
        args = (*args, plan_start)
    row = conn.execute(
        f"""
        SELECT MAX(event_ts_ms) AS newest FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND {clause}trade_id<=?
        """,  # noqa: S608 - clause is a fixed literal
        (*args, bound.trade_s),
    ).fetchone()
    newest = None if row is None or row["newest"] is None else int(row["newest"])
    if newest is None or newest >= observed:
        return None
    evidence: dict[str, object] = {
        "op": POSITION_REDUCTION_PENDING_OP,
        "account_fp": account_fp,
        "trade_s": bound.trade_s,
        "floor": plan_start,
        "position": _qty_text(position),
        "total": _qty_text(total),
        "newest_trade_ms": newest,
    }
    if _reduction_recorded(conn, venue, bound.symbol, evidence):
        return None
    return evidence


def _reduction_recorded(
    conn: sqlite3.Connection, venue: str, symbol: str, evidence: Mapping[str, object]
) -> bool:
    """True when the latest stored deferral for this account and symbol is these exact facts."""
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE kind='resolve_defer' AND venue=? AND symbol=?
          AND attempt_id IS NULL AND intent_id IS NULL
          AND CASE WHEN json_valid(detail_json) THEN
            json_extract(detail_json, '$.op')=? AND json_extract(detail_json, '$.account_fp')=?
          END
        ORDER BY id DESC LIMIT 1
        """,
        (venue, symbol, POSITION_REDUCTION_PENDING_OP, evidence["account_fp"]),
    ).fetchone()
    return row is not None and _defer_detail(row["detail_json"]) == dict(evidence)


def _store_reduction_deferral(
    conn: sqlite3.Connection, *, venue: str, symbol: str, evidence: Mapping[str, object], now_ms: int
) -> None:
    """Append the one deferral event. Inside the caller's transaction; no ledger fact is written."""
    append_event_in_tx(
        conn,
        kind="resolve_defer",
        now_ms=now_ms,
        venue=venue,
        symbol=symbol,
        detail=dict(evidence),
    )


def _parent_query_count(conn: sqlite3.Connection, attempt_id: str, algo_id: str) -> int:
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE attempt_id=? AND kind='resolve_defer'
        """,
        (attempt_id,),
    ).fetchall()
    count = 0
    for row in rows:
        detail = _defer_detail(row["detail_json"])
        if detail.get("op") == "parent_query" and detail.get("algo_id") == algo_id:
            count += 1
    return count


def _remember_parent(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    intent_id: str,
    symbol: str,
    algo_id: str,
    payload: Mapping[str, Any] | None,
    venue: str,
    account_fp: str,
    now_ms: int,
    query_s: int,
    keep: int,
) -> None:
    """Remember a childless parent. The mark row is the latest one.

    Audit events stop once ``keep`` parent-query rows exist for this attempt
    and algo id. The throttle reads the mark, not the event history.
    """
    status = None if payload is None else _status_text(payload)
    child = _child_order_id(payload)
    if child != "":
        return
    if status in _ALGO_CHILDLESS_TERMINAL:
        op = "parent_terminal"
        nxt: int | None = None
        detail: dict[str, object] = {"op": op, "algo_id": algo_id, "status": status}
    else:
        op = "parent_query"
        nxt = now_ms + query_s * _MS_PER_S
        detail = {"op": op, "algo_id": algo_id, "next_ms": nxt}
    conn.execute(
        """
        INSERT INTO assist_quick_parent_mark (
            attempt_id, algo_id, venue, account_fp, symbol, intent_id,
            op, status, next_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(attempt_id, algo_id) DO UPDATE SET
            venue=excluded.venue,
            account_fp=excluded.account_fp,
            symbol=excluded.symbol,
            intent_id=excluded.intent_id,
            op=excluded.op,
            status=excluded.status,
            next_ms=excluded.next_ms,
            updated_at_ms=excluded.updated_at_ms
        """,
        (attempt_id, algo_id, venue, account_fp, symbol, intent_id, op, status, nxt, now_ms),
    )
    if op == "parent_query" and _parent_query_count(conn, attempt_id, algo_id) >= keep:
        return
    append_event_in_tx(
        conn,
        kind="resolve_defer",
        now_ms=now_ms,
        venue=venue,
        symbol=symbol,
        intent_id=intent_id,
        attempt_id=attempt_id,
        detail=detail,
    )


def _apply_algo_child(
    conn: sqlite3.Connection,
    item: _ChildFact,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    query_s: int,
    keep: int,
) -> None:
    """Persist a proven execution child. The caller holds the transaction."""
    symbol, algo_id, attempt_id, intent_id, payload = item
    if payload is None:
        _remember_parent(
            conn,
            attempt_id=attempt_id,
            intent_id=intent_id,
            symbol=symbol,
            algo_id=algo_id,
            payload=None,
            venue=venue,
            account_fp=account_fp,
            now_ms=now_ms,
            query_s=query_s,
            keep=keep,
        )
        return
    reported = _id_text(payload.get("algoId", payload.get("algo_id")))
    if reported != "" and reported != algo_id:
        return
    _remember_parent(
        conn,
        attempt_id=attempt_id,
        intent_id=intent_id,
        symbol=symbol,
        algo_id=algo_id,
        payload=payload,
        venue=venue,
        account_fp=account_fp,
        now_ms=now_ms,
        query_s=query_s,
        keep=keep,
    )
    actual = _child_order_id(payload)
    if actual == "":
        return
    attach_ref_in_tx(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        kind="regular",
        exchange_id=actual,
        attempt_id=attempt_id,
        intent_id=intent_id,
        role="algo_child",
        now_ms=now_ms,
        parent_exchange_id=algo_id,
    )


def _trade_cursor(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> int | None:
    row = conn.execute(
        """
        SELECT last_trade_id FROM assist_quick_ledger_watermark
        WHERE venue=? AND account_fp=? AND symbol=? AND stream='trades'
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    if row is None or row["last_trade_id"] is None:
        return None
    return int(row["last_trade_id"])


def _flat_refuses_account(view: LedgerView, symbol: str, eps: Decimal) -> bool:
    """True when a flat exchange still has Quick quantity the account must refuse.

    A ref conflict always refuses, including when Quick's attributed quantity
    is zero. An external close or an overfill is exempt only when there is no
    ref conflict: quarantine already covers that symbol. No contradiction at
    all, while Quick still attributes quantity, is a mismatch too.
    """
    attributed = Decimal("0")
    external_or_overfill = False
    ref_conflict = False
    for intent in view.intents:
        if intent.symbol != symbol:
            continue
        attributed += intent.open_qty
        if intent.external or intent.overfill:
            external_or_overfill = True
        if intent.ref_conflict:
            ref_conflict = True
    if ref_conflict:
        return True
    if _abs(attributed) <= eps:
        return False
    if external_or_overfill:
        return False
    return True


def reconcile_symbol_in_tx(
    conn: sqlite3.Connection,
    bound: BoundRead,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    server_ms: int,
    settings: LedgerSettings,
    children: tuple[_ChildFact, ...] = (),
) -> str | None:
    """Store this symbol's facts and check conservation. Does not commit.

    The same function serves admit, fill ingest, and repair. A returned reason
    still leaves the inserted facts in the caller's transaction.
    """
    if not conn.in_transaction:
        raise RuntimeError("reconcile_symbol_in_tx requires an open transaction")
    symbol = bound.symbol
    _backfill_refs(conn, venue, account_fp, symbol, now_ms)
    for item in children:
        if item[0] == symbol:
            _apply_algo_child(
                conn,
                item,
                venue=venue,
                account_fp=account_fp,
                now_ms=now_ms,
                query_s=settings.algo_parent_query_s,
                keep=settings.parent_query_keep,
            )
    for trade in bound.trades:
        if trade.trade_id > bound.trade_s:
            continue
        _insert_fill(conn, venue=venue, account_fp=account_fp, symbol=symbol, trade=trade, now_ms=now_ms)
    attribute_in_tx(conn, venue, account_fp, symbol)
    _attach_children(
        conn, venue=venue, account_fp=account_fp, symbol=symbol, algos=bound.algos, now_ms=now_ms
    )
    attribute_in_tx(conn, venue, account_fp, symbol)
    _freeze_alloc_rule(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        rule=settings.reduction_alloc,
        now_ms=now_ms,
    )
    # Anchor on the live or still-settling generation, not the oldest plan.
    # A flat position with no live plan and no unresolved attempt is a proven
    # boundary: the cursor already committed with the facts is the next read,
    # and an incomplete recent window is not summed again.
    floors = _generation_floors(conn, venue, account_fp, (symbol,), settings, now_ms=now_ms)
    plan_start = floors.get(symbol)
    view_now = project(conn, venue, account_fp, settings, now_ms=now_ms)
    unresolved = symbol in view_now.unresolved_symbols
    if plan_start is not None or unresolved or bound.position_amt != 0:
        total = _stored_qty(conn, venue, account_fp, symbol, start=plan_start, end=bound.trade_s)
        history_ok = _abs(total - bound.position_amt) <= settings.qty_epsilon
        if not history_ok and bound.concurrent:
            # The first trade page can predate the position in a concurrent read.
            same_side = total == 0 or (total > 0) == (bound.position_amt > 0)
            if same_side and _abs(bound.position_amt) - _abs(total) > settings.qty_epsilon:
                raise _PositionExcessPending()
            # A same-side reduction (or a flat position) while the newest stored
            # trade predates the position: the trade page may lag a reducing
            # fill. Defer once per identical facts; the next identical read is
            # an ordinary mismatch.
            evidence = _reduction_deferral(
                conn,
                bound,
                venue=venue,
                account_fp=account_fp,
                total=total,
                plan_start=plan_start,
                eps=settings.qty_epsilon,
            )
            if evidence is not None:
                raise _PositionExcessPending(evidence)
    else:
        history_ok = True
    if not history_ok:
        reason: str | None = "position_mismatch"
    else:
        view = project(conn, venue, account_fp, settings, now_ms=now_ms)
        # A flat exchange while Quick still attributes quantity is a mismatch.
        # An external close or an overfill is already quarantined, so that
        # symbol is refused by quarantine scope and the rest of the account
        # is not. A ref conflict is not that exemption.
        if bound.position_amt == 0 and _flat_refuses_account(view, symbol, settings.qty_epsilon):
            reason = "position_mismatch"
        else:
            reason = None
    _note_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="positions",
        server_ts=server_ms,
        last_trade_id=None,
        now_ms=now_ms,
    )
    _note_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="trades",
        server_ts=server_ms,
        last_trade_id=bound.trade_s,
        now_ms=now_ms,
    )
    return reason


def _insert_income(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    tran_id: str,
    amount: str,
    event_ts: int,
    now_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_ledger_entry (
            venue, account_fp, symbol, resource, source, source_id, entry_kind,
            amount, state, exchange_event_ts_ms, created_at_ms, updated_at_ms
        ) VALUES (?,?,?,'risk','income',?,'realised',?,'consumed',?,?,?)
        ON CONFLICT(venue, account_fp, symbol, resource, source, source_id, entry_kind) DO NOTHING
        """,
        (venue, account_fp, symbol, tran_id, amount, event_ts, now_ms, now_ms),
    )


def _plan_rows(conn: sqlite3.Connection, venue: str, account_fp: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT intent_id, symbol, side, planned_qty, planned_risk_u, planned_margin,
                   planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms
            FROM assist_quick_intent_plan
            WHERE venue=? AND account_fp=?
            """,
            (venue, account_fp),
        )
    )


def _fills(conn: sqlite3.Connection, venue: str, account_fp: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT symbol, trade_id, qty_signed, realized_pnl, commission, commission_asset,
                   asset_price, event_ts_ms, intent_id, attempt_id, leg
            FROM assist_quick_fill
            WHERE venue=? AND account_fp=?
            ORDER BY event_ts_ms, trade_id
            """,
            (venue, account_fp),
        )
    )


@dataclass(frozen=True)
class _Settle:
    """One permanent close of a Quick generation.

    The generation stays flat after this ack. ``through_trade_id`` and
    ``boundary_ts_ms`` are the trade and time cutoffs. ``known_trade_ids``
    are the fills already stored with a trade id above the generation floor.
    A later fill inside that cutoff, or a new fill attributed to this intent,
    contradicts the settlement and does not return the quantity.
    """

    through_trade_id: int
    boundary_ts_ms: int
    known_trade_ids: frozenset[int]


def _latest_settle(items: tuple[_Settle, ...]) -> _Settle | None:
    chosen: _Settle | None = None
    for item in items:
        if chosen is None or item.through_trade_id >= chosen.through_trade_id:
            chosen = item
    return chosen


def _leg_sums(fills: list[sqlite3.Row], *, ts: int | None = None) -> tuple[Decimal, Decimal]:
    """Absolute entry and reducing quantity. ``ts`` drops fills after that time.

    A reducing fill at exactly ``ts`` stays out of the sum. A funding debit
    printed on the exit millisecond still belongs to the open generation.
    """
    entry = Decimal("0")
    exit_qty = Decimal("0")
    for fill in fills:
        if fill["leg"] is None:
            continue
        when = int(fill["event_ts_ms"])
        leg = str(fill["leg"])
        if ts is not None and (when > ts or (when == ts and leg in _REDUCING_LEGS)):
            continue
        qty = _abs(Decimal(str(fill["qty_signed"])))
        if leg in _ENTRY_LEGS:
            entry += qty
        elif leg in _REDUCING_LEGS:
            exit_qty += qty
    return entry, exit_qty


def _open_at(
    fills: list[sqlite3.Row],
    ts: int,
    eps: Decimal,
    settles: tuple[_Settle, ...] = (),
) -> bool:
    """True when this generation is open for a funding print at ``ts``.

    Funding after the settle boundary stays out. A print exactly on that
    boundary stays in when a reducing fill shares the millisecond, because
    ``_leg_sums`` still treats that fill as open. A boundary with no reducing
    fill at ``ts`` stays closed. Projection, slots, and dispatch do not call
    this.
    """
    latest = _latest_settle(settles)
    if latest is not None and ts > latest.boundary_ts_ms:
        return False
    if latest is not None and ts == latest.boundary_ts_ms:
        on_exit = any(
            fill["leg"] is not None and int(fill["event_ts_ms"]) == ts and str(fill["leg"]) in _REDUCING_LEGS
            for fill in fills
        )
        if not on_exit:
            return False
    entry, exit_qty = _leg_sums(fills, ts=ts)
    return entry - exit_qty > eps


def _funding_attributions(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
    settles: Mapping[str, tuple[_Settle, ...]],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[tuple[str, Decimal, int], ...]:
    """Signed funding attributed once, as ``(intent_id, amount, event_ms)``.

    Ownership matches ``_funding_loss``. ``symbol_all`` attaches the row to
    the earliest plan on that symbol. ``open_window`` attaches it to the
    first plan that was open at the event. A positive amount is included
    here; the loss sum drops it. ``start_ms`` is inclusive and ``end_ms``
    is exclusive. Both unset means every stored event.
    """
    by_intent: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent.setdefault(str(fill["intent_id"]), []).append(fill)
    rows = conn.execute(
        """
        SELECT symbol, amount, exchange_event_ts_ms
        FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND resource='risk'
          AND source='income' AND entry_kind='realised'
        """,
        (venue, account_fp),
    ).fetchall()
    found: list[tuple[str, Decimal, int]] = []
    for row in rows:
        amount = Decimal(str(row["amount"]))
        symbol = str(row["symbol"])
        when = int(row["exchange_event_ts_ms"])
        if start_ms is not None and when < start_ms:
            continue
        if end_ms is not None and when >= end_ms:
            continue
        owned = [plan for plan in plans if str(plan["symbol"]) == symbol]
        if not owned:
            continue
        earliest = min(int(plan["created_at_ms"]) for plan in owned)
        if when < earliest:
            continue
        if settings.funding_attribution == "symbol_all":
            host = min(owned, key=lambda plan: int(plan["created_at_ms"]))
            found.append((str(host["intent_id"]), amount, when))
            continue
        for plan in owned:
            intent_id = str(plan["intent_id"])
            if _open_at(
                by_intent.get(intent_id, []),
                when,
                settings.qty_epsilon,
                settles.get(intent_id, ()),
            ):
                found.append((intent_id, amount, when))
                break
    return tuple(found)


def _funding_loss(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
    settles: Mapping[str, tuple[_Settle, ...]],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> Decimal:
    """Positive USDT of negative funding. Profits are not subtracted.

    The window is the exchange event time. Unset bounds keep the all-time sum.
    """
    total = Decimal("0")
    for _intent_id, amount, _when in _funding_attributions(
        conn,
        venue,
        account_fp,
        settings,
        plans,
        fills,
        settles,
        start_ms=start_ms,
        end_ms=end_ms,
    ):
        if amount >= 0:
            continue
        total -= amount
    return total


def _fee_loss(fill: sqlite3.Row) -> tuple[Decimal, bool]:
    amount, other = net_trade_amount(
        str(fill["realized_pnl"] or "0"),
        str(fill["commission"] or "0"),
        str(fill["commission_asset"] or ""),
        None if fill["asset_price"] is None else str(fill["asset_price"]),
    )
    if other is not None or amount is None:
        return Decimal("0"), True
    parsed = Decimal(amount)
    if parsed < 0:
        return -parsed, False
    return Decimal("0"), False


def _funding_settles(
    conn: sqlite3.Connection,
    venue: str,
    plan_ids: set[str],
) -> dict[str, tuple[_Settle, ...]]:
    """External settles for this account's plans. Same rows ``project`` uses."""
    events = conn.execute(
        """
        SELECT id, intent_id, attempt_id, symbol, kind, detail_json
        FROM assist_quick_event
        WHERE kind='external_settle' AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    rows: dict[str, list[_Settle]] = {}
    for event in events:
        if event["intent_id"] is None or str(event["intent_id"]) not in plan_ids:
            continue
        parsed = _parse_settle(event)
        if parsed is not None:
            rows.setdefault(str(event["intent_id"]), []).append(parsed)
    return {key: tuple(value) for key, value in rows.items()}


def day_gross_loss_usdt(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    *,
    day_start_ms: int,
    day_end_ms: int,
) -> tuple[Decimal, bool]:
    """Positive loss USDT for exchange events in ``[day_start_ms, day_end_ms)``.

    Fee segments use ``_fee_loss``. Funding segments use ``_funding_loss``
    over the same window. A profit or a funding credit does not reduce the
    sum, including one dated after the admission clock. A loss inside the
    window counts, including one dated after that clock. The second value
    is true when a fee inside the window cannot be priced. This is the loss
    the day cap and a later report both read. The all-time
    ``LedgerView.gross_loss_usdt`` is unchanged.
    """
    plans = _plan_rows(conn, venue, account_fp)
    fills = _fills(conn, venue, account_fp)
    settles = _funding_settles(conn, venue, {str(plan["intent_id"]) for plan in plans})
    gross = _funding_loss(
        conn,
        venue,
        account_fp,
        settings,
        plans,
        fills,
        settles,
        start_ms=day_start_ms,
        end_ms=day_end_ms,
    )
    incomplete = False
    for fill in fills:
        if fill["intent_id"] is None or fill["leg"] is None:
            continue
        when = int(fill["event_ts_ms"])
        if when < day_start_ms or when >= day_end_ms:
            continue
        loss, bad = _fee_loss(fill)
        gross += loss
        if bad:
            incomplete = True
    return gross, incomplete


def project(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings | None = None,
    *,
    now_ms: int | None = None,
) -> LedgerView:
    """Pure projection of stored facts. Does not write and does not call the client.

    Each call reads the current rows. ``now_ms`` is the clock for the no-attempt
    plan TTL. ``None`` does not expire a plan.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    (
        intents,
        open_qty,
        exposure,
        algo_slots,
        gross,
        fee_bad,
        unresolved,
        contradicted,
        quick_orders,
        quick_algos,
    ) = _project_facts(conn, venue_s, account_s, resolved, now_ms)
    return LedgerView(
        intents,
        open_qty,
        exposure,
        algo_slots,
        gross,
        fee_bad,
        unresolved,
        contradicted,
        quick_orders,
        quick_algos,
    )


def _event_symbol(event: sqlite3.Row, detail: Mapping[str, object]) -> str | None:
    named = detail.get("symbol")
    if type(named) is str:
        return named
    if event["symbol"] is None:
        return None
    return str(event["symbol"])


def _event_detail(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    try:
        detail = json.loads(str(raw))
    except json.JSONDecodeError:
        return {}
    if type(detail) is not dict:
        return {}
    return detail


def _active_ref_conflicts(
    attempts: list[sqlite3.Row],
    refs: list[sqlite3.Row],
    events: list[sqlite3.Row],
) -> set[str]:
    """Intents whose contested id is still owned by another attempt.

    Every contradiction event is checked. A ``created`` or ``adopted`` claim
    has no owner release. It stays active, and under C3 the whole account
    stays refused, until the complaining attempt holds any canonical ref.
    ``owner_clear`` releases only an ``algo_child`` claim, and only that
    child id. Owning the algo parent does not clear it.
    """
    owners: dict[tuple[str, str, str], str] = {}
    canonical: set[str] = set()
    cleared_children: set[tuple[str, str]] = set()
    for event in events:
        if str(event["kind"]) != "owner_clear" or event["attempt_id"] is None:
            continue
        detail = _event_detail(event["detail_json"])
        exchange_id = detail.get("exchange_id")
        if detail.get("op") == "clear_algo_child" and type(exchange_id) is str:
            cleared_children.add((str(event["attempt_id"]), exchange_id))
    for ref in refs:
        owners[(str(ref["symbol"]), str(ref["kind"]), str(ref["exchange_id"]))] = str(ref["attempt_id"])
        if str(ref["role"]) in {"created", "adopted"}:
            canonical.add(str(ref["attempt_id"]))
    intent_of = {str(row["attempt_id"]): str(row["intent_id"]) for row in attempts}
    found: set[str] = set()
    for event in events:
        if str(event["kind"]) != "contradiction" or event["attempt_id"] is None:
            continue
        attempt_id = str(event["attempt_id"])
        detail = _event_detail(event["detail_json"])
        if detail.get("op") != "ref_conflict":
            continue
        kind = detail.get("kind")
        exchange_id = detail.get("exchange_id")
        role = detail.get("role")
        symbol = None if event["symbol"] is None else str(event["symbol"])
        if type(kind) is not str or type(exchange_id) is not str or symbol is None:
            continue
        owner = owners.get((symbol, kind, exchange_id))
        if role == "algo_child":
            if (attempt_id, exchange_id) in cleared_children:
                continue
            if owner is None or owner == attempt_id:
                continue
        elif attempt_id in canonical or owner is None or owner == attempt_id:
            continue
        intent = intent_of.get(attempt_id)
        if intent is None and event["intent_id"] is not None:
            intent = str(event["intent_id"])
        if intent is not None:
            found.add(intent)
    return found


def _exposure_floor(planned_risk: Decimal, planned_qty: Decimal, entry_cum: Decimal) -> Decimal:
    """``max(planned_risk, planned_risk * entry_cum / planned_qty)``."""
    if entry_cum == 0 or planned_qty == 0:
        return planned_risk
    filled = planned_risk * entry_cum / planned_qty
    if planned_risk > filled:
        return planned_risk
    return filled


@dataclass(frozen=True)
class _Alloc:
    """Ordered allocation of one generation's non-Quick reductions (§3.5.3).

    ``bot_debit`` is the part of this plan's attributed holding that owner or
    unattributed reducing trades took. ``segments`` lists, per such trade, the
    share of its realised PnL and fee that belongs to the bot. ``hit_id`` is
    the first trade whose ownership cannot be proven.
    """

    bot_debit: Decimal
    owner_qty: Decimal
    hit_id: int | None
    segments: tuple[tuple[int, Decimal], ...]


_ALLOC_RULES = frozenset({"owner_first", "pro_rata"})


def _allocate(
    plan: sqlite3.Row,
    fills: list[sqlite3.Row],
    ack_through: int,
    eps: Decimal,
    *,
    rule: str = "owner_first",
    trusted: bool = True,
) -> _Alloc:
    """Walk the symbol's stored trades in order and place non-Quick reductions.

    A generation starts flat (the position must equal the stored trades since
    ``generation_start_trade_id``), so owner quantity is exactly the
    same-direction trades this plan does not own. A reducing non-Quick trade
    debits owner quantity first (``owner_first``) or both shares in proportion
    (``pro_rata``); an excess falls on the bot. What cannot be proven stays a
    hit, the old contradiction: an untrusted context (an unresolved reducing
    attempt, an unknown held attempt or a reference conflict), a trade that
    takes the position to zero or through it, a reduction by another Quick
    plan's order, a share larger than what that side holds. Fills at or before
    an owner acknowledgement are already settled. Bot-origin fills debit the
    bot first by their own leg, so they never touch owner quantity here.
    """
    start = int(plan["generation_start_trade_id"])
    symbol = str(plan["symbol"])
    intent_id = str(plan["intent_id"])
    sign = Decimal("1") if str(plan["side"]) == "long" else Decimal("-1")
    ordered = sorted(
        (fill for fill in fills if str(fill["symbol"]) == symbol),
        key=lambda fill: (int(fill["event_ts_ms"]), int(fill["trade_id"])),
    )
    zero = Decimal("0")
    bot = zero
    owner = zero
    debit = zero
    segments: list[tuple[int, Decimal]] = []
    for fill in ordered:
        trade_id = int(fill["trade_id"])
        units = Decimal(str(fill["qty_signed"])) * sign
        owned = fill["intent_id"] is not None and str(fill["intent_id"]) == intent_id
        if owned:
            if fill["leg"] is not None:
                bot += units
            continue
        if trade_id <= start or trade_id <= ack_through:
            continue
        if units > 0:
            owner += units
            continue
        if bot <= eps:
            # Nothing of the bot's to reduce: owner quantity only.
            owner = max(zero, owner + units)
            continue
        reduce_by = -units
        total = bot + owner
        foreign = fill["intent_id"] is not None
        if foreign or not trusted or total - reduce_by <= eps:
            return _Alloc(debit, owner, trade_id, tuple(segments))
        if rule == "pro_rata":
            from_bot = reduce_by * bot / total
        else:
            from_bot = max(zero, reduce_by - owner)
        from_owner = reduce_by - from_bot
        if from_bot > bot + eps or from_owner > owner + eps:
            return _Alloc(debit, owner, trade_id, tuple(segments))
        bot = max(zero, bot - from_bot)
        owner = max(zero, owner - from_owner)
        if from_bot > eps:
            debit += from_bot
            segments.append((trade_id, from_bot / reduce_by))
    return _Alloc(debit, owner, None, tuple(segments))


def _external_hit_id(
    plan: sqlite3.Row,
    fills: list[sqlite3.Row],
    ack_through: int,
    eps: Decimal,
    *,
    rule: str = "owner_first",
    trusted: bool = True,
) -> int | None:
    """Trade id of the first non-Quick fill whose ownership cannot be proven.

    Same-direction quantity is owner quantity, not a hit, and a reduction the
    ordered allocation can place is not a hit either (``_allocate``).
    """
    return _allocate(plan, fills, ack_through, eps, rule=rule, trusted=trusted).hit_id


def _external_ownership_hit(
    plan: sqlite3.Row,
    fills: list[sqlite3.Row],
    ack_through: int,
    eps: Decimal,
    *,
    rule: str = "owner_first",
    trusted: bool = True,
) -> bool:
    """True when a non-Quick reduction of Quick's quantity cannot be allocated."""
    return _external_hit_id(plan, fills, ack_through, eps, rule=rule, trusted=trusted) is not None


def _frozen_rules(conn: sqlite3.Connection, venue: str) -> dict[str, str]:
    """The allocation rule each plan froze at its first ingest. First write wins."""
    found: dict[str, str] = {}
    rows = conn.execute(
        """
        SELECT intent_id, detail_json FROM assist_quick_event
        WHERE kind='alloc_rule' AND intent_id IS NOT NULL AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    for row in rows:
        rule = _event_detail(row["detail_json"]).get("rule")
        if type(rule) is str and rule in _ALLOC_RULES:
            found.setdefault(str(row["intent_id"]), rule)
    return found


def _freeze_alloc_rule(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    rule: str,
    now_ms: int,
) -> None:
    """Record ``quick_reduction_alloc`` once per plan so a replay splits the same way.

    The rule only matters once a non-Quick trade moves against the plan's
    side, and trades are stored in this same transaction, so it is frozen at
    the first ingest that stores one. A plan no such trade ever touched needs
    no record. The first record wins; a later setting change never moves it.
    """
    if rule not in _ALLOC_RULES:
        return
    frozen = _frozen_rules(conn, venue)
    rows = conn.execute(
        """
        SELECT intent_id, side, generation_start_trade_id FROM assist_quick_intent_plan
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    stored = [fill for fill in _fills(conn, venue, account_fp) if str(fill["symbol"]) == symbol]
    for row in rows:
        intent_id = str(row["intent_id"])
        if intent_id in frozen:
            continue
        sign = Decimal("1") if str(row["side"]) == "long" else Decimal("-1")
        start = int(row["generation_start_trade_id"])
        against = any(
            int(fill["trade_id"]) > start
            and (fill["intent_id"] is None or str(fill["intent_id"]) != intent_id)
            and Decimal(str(fill["qty_signed"])) * sign < 0
            for fill in stored
        )
        if not against:
            continue
        conn.execute(
            """
            INSERT INTO assist_quick_event (
                intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
            ) VALUES (?,NULL,?,?,'alloc_rule',NULL,?,?)
            """,
            (intent_id, venue, symbol, json.dumps({"rule": rule}, sort_keys=True), now_ms),
        )


def _known_trade_ids(raw: object) -> frozenset[int] | None:
    if type(raw) is not list:
        return None
    found: list[int] = []
    for item in raw:
        if type(item) is not int:
            return None
        found.append(item)
    return frozenset(found)


def _parse_settle(event: sqlite3.Row) -> _Settle | None:
    detail = _event_detail(event["detail_json"])
    through = detail.get("through_trade_id")
    boundary = detail.get("boundary_ts_ms")
    if type(through) is not int or type(boundary) is not int:
        return None
    known = _known_trade_ids(detail.get("known_trade_ids"))
    if known is None:
        known = frozenset()
    return _Settle(through, boundary, known)


def _settlement_contradicted(
    fills: list[sqlite3.Row],
    symbol: str,
    intent_id: str,
    settle: _Settle,
    floor: int,
) -> bool:
    """True when a fill disagrees with a permanent close.

    A fill at or before the cutoff that was not in the ack, or any later
    fill attributed to this intent, re-quarantines the symbol. A fill with
    trade id at or below the generation floor is outside this generation,
    matching attribution (``trade_id > floor``). The open quantity stays zero.
    """
    for fill in fills:
        if str(fill["symbol"]) != symbol:
            continue
        trade_id = int(fill["trade_id"])
        if trade_id <= floor:
            continue
        if trade_id <= settle.through_trade_id and trade_id not in settle.known_trade_ids:
            return True
        if (
            trade_id > settle.through_trade_id
            and fill["intent_id"] is not None
            and str(fill["intent_id"]) == intent_id
        ):
            return True
    return False


def _project_facts(
    conn: sqlite3.Connection,
    venue_s: str,
    account_s: str,
    resolved: LedgerSettings,
    now_ms: int | None,
) -> tuple[
    tuple[IntentView, ...],
    tuple[tuple[str, Decimal], ...],
    Decimal,
    int,
    Decimal,
    bool,
    frozenset[str],
    frozenset[str],
    frozenset[tuple[str, str]],
    frozenset[tuple[str, str]],
]:
    eps = resolved.qty_epsilon
    plans = _plan_rows(conn, venue_s, account_s)
    fills = _fills(conn, venue_s, account_s)
    attempts = conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, leg, state, terminal_outcome,
               planned_used, dispatch_signed_ts_ms, exchange_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
        """,
        (venue_s, account_s),
    ).fetchall()
    refs = conn.execute(
        """
        SELECT symbol, kind, exchange_id, attempt_id, intent_id, role
        FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=?
        """,
        (venue_s, account_s),
    ).fetchall()
    intent_state = {
        str(row["intent_id"]): str(row["state"])
        for row in conn.execute(
            "SELECT intent_id, state FROM assist_quick_intent WHERE venue=? AND account_fp=?",
            (venue_s, account_s),
        )
    }
    events = conn.execute(
        """
        SELECT id, intent_id, attempt_id, symbol, kind, detail_json FROM assist_quick_event
        WHERE kind IN (
            'contradiction', 'quarantine_on', 'quarantine_off', 'owner_clear', 'external_settle'
        )
          AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue_s,),
    ).fetchall()
    plan_ids = {str(plan["intent_id"]) for plan in plans}
    attempt_ids = {str(row["attempt_id"]) for row in attempts}
    # Plan events stay on this account's plans. A plan-less attempt is still
    # this venue and account: its owner_clear is scoped by the attempt id.
    account_events = [
        event
        for event in events
        if (event["intent_id"] is not None and str(event["intent_id"]) in plan_ids)
        or (
            str(event["kind"]) == "owner_clear"
            and event["attempt_id"] is not None
            and str(event["attempt_id"]) in attempt_ids
        )
    ]
    latch: dict[str, str] = {}
    cleared: set[str] = set()
    external_ack: dict[str, int] = {}
    settle_rows: dict[str, list[_Settle]] = {}
    for event in account_events:
        kind = str(event["kind"])
        detail = _event_detail(event["detail_json"])
        if kind == "external_settle":
            parsed = _parse_settle(event)
            if parsed is not None and event["intent_id"] is not None:
                settle_rows.setdefault(str(event["intent_id"]), []).append(parsed)
            continue
        if kind == "owner_clear":
            op = detail.get("op")
            if event["attempt_id"] is not None and op in {None, "clear_unresolved"}:
                cleared.add(str(event["attempt_id"]))
            if op == "clear_external":
                named = _event_symbol(event, detail)
                through = detail.get("through_trade_id")
                if named is not None and type(through) is int:
                    external_ack[named] = max(external_ack.get(named, 0), through)
            continue
        if kind == "contradiction":
            continue
        latch[str(event["intent_id"])] = kind
    settles = {key: tuple(value) for key, value in settle_rows.items()}
    ref_conflicts = _active_ref_conflicts(list(attempts), list(refs), account_events)
    ref_attempts = {str(row["attempt_id"]) for row in refs}
    ref_intents = {str(row["intent_id"]) for row in refs}
    by_intent_attempts: dict[str, list[sqlite3.Row]] = {}
    unresolved: set[str] = set()
    for row in attempts:
        by_intent_attempts.setdefault(str(row["intent_id"]), []).append(row)
        attempt_id = str(row["attempt_id"])
        if _maybe_sent(row) and attempt_id not in ref_attempts and attempt_id not in cleared:
            unresolved.add(str(row["symbol"]))
    by_intent_fills: dict[str, list[sqlite3.Row]] = {}
    by_attempt_entry: dict[str, Decimal] = {}
    for fill in fills:
        if fill["leg"] is not None and fill["attempt_id"] is not None and str(fill["leg"]) in _ENTRY_LEGS:
            attempt_key = str(fill["attempt_id"])
            by_attempt_entry[attempt_key] = by_attempt_entry.get(attempt_key, Decimal("0")) + _abs(
                Decimal(str(fill["qty_signed"]))
            )
        if fill["intent_id"] is None:
            continue
        by_intent_fills.setdefault(str(fill["intent_id"]), []).append(fill)
    orphan_symbols: set[str] = set()
    for fill in fills:
        if fill["intent_id"] is not None and str(fill["intent_id"]) not in plan_ids:
            orphan_symbols.add(str(fill["symbol"]))
    closed_ids: set[str] = set()
    alloc_rules = _frozen_rules(conn, venue_s)
    intents: list[IntentView] = []
    signed_by_symbol: dict[str, Decimal] = {}
    exposure = Decimal("0")
    algo_slots = 0
    gross = _funding_loss(conn, venue_s, account_s, resolved, plans, fills, settles)
    fee_bad = False
    for plan in plans:
        intent_id = str(plan["intent_id"])
        symbol = str(plan["symbol"])
        side = str(plan["side"])
        planned_qty = Decimal(str(plan["planned_qty"]))
        planned_risk = Decimal(str(plan["planned_risk_u"]))
        intent_fills = by_intent_fills.get(intent_id, [])
        entry, exit_qty = _leg_sums(intent_fills)
        for fill in intent_fills:
            if fill["leg"] is None:
                continue
            loss, bad = _fee_loss(fill)
            gross += loss
            if bad:
                fee_bad = True
        # A clear closes the whole generation. Later fills do not give it back.
        latest = _latest_settle(settles.get(intent_id, ()))
        permanent = latest is not None
        if permanent:
            closed_ids.add(intent_id)
            assert latest is not None
            open_qty = Decimal("0")
            external = False
            overfill = False
            settlement_bad = _settlement_contradicted(
                fills,
                symbol,
                intent_id,
                latest,
                int(plan["generation_start_trade_id"]),
            )
        else:
            # Owner and unattributed reductions are placed by the ordered walk
            # with the rule this plan froze (§3.5.3). A reducing attempt whose
            # sent state is not resolved could own such a trade, so it is not
            # proof: the trade stays an ownership hit until the attempt maps.
            plan_attempts = by_intent_attempts.get(intent_id, [])
            trusted = intent_id not in ref_conflicts and not any(
                str(row["leg"]) in _REDUCING_LEGS
                and str(row["attempt_id"]) not in cleared
                and (
                    str(row["state"]) == "UNKNOWN_HELD"
                    or (_maybe_sent(row) and str(row["attempt_id"]) not in ref_attempts)
                )
                for row in plan_attempts
            )
            alloc = _allocate(
                plan,
                fills,
                external_ack.get(symbol, 0),
                eps,
                rule=alloc_rules.get(intent_id, resolved.reduction_alloc),
                trusted=trusted,
            )
            open_qty = entry - exit_qty - alloc.bot_debit
            overfill = exit_qty + alloc.bot_debit > entry + eps
            external = alloc.hit_id is not None
            settlement_bad = False
            # The bot's share of an owner reducing trade's PnL and fee is the bot's.
            if alloc.segments:
                by_trade = {int(row["trade_id"]): row for row in fills if str(row["symbol"]) == symbol}
                for trade_id, share in alloc.segments:
                    row = by_trade.get(trade_id)
                    if row is None:
                        continue
                    loss, bad = _fee_loss(row)
                    gross += loss * share
                    if bad:
                        fee_bad = True
        conflict = intent_id in ref_conflicts
        attempt_rows = by_intent_attempts.get(intent_id, [])
        pending = any(
            _maybe_sent(row)
            and str(row["attempt_id"]) not in ref_attempts
            and str(row["attempt_id"]) not in cleared
            for row in attempt_rows
        )
        entry_sent = any(str(row["leg"]) in _ENTRY_LEGS for row in attempt_rows)
        hold = intent_state.get(intent_id) in _HOLD_STATES or any(
            str(row["state"]) == "UNKNOWN_HELD"
            and str(row["attempt_id"]) not in cleared
            and (entry_sent or str(row["leg"]) not in {"margin", "leverage"})
            for row in attempt_rows
        )
        derived = overfill or conflict or external or settlement_bad
        latched = latch.get(intent_id) == "quarantine_on"
        if resolved.quarantine_mode == "sticky":
            contradicted = derived or latched
        else:
            contradicted = derived
        entry_rows = [row for row in attempt_rows if str(row["leg"]) in _ENTRY_LEGS]

        def _row_done(
            row: sqlite3.Row,
            *,
            setup_only: bool = not entry_rows,
            filled: bool = intent_id in by_intent_fills,
        ) -> bool:
            state = str(row["state"])
            attempt_id = str(row["attempt_id"])
            leg = str(row["leg"])
            owned_fill = by_attempt_entry.get(attempt_id, Decimal("0"))
            if state == "TERMINAL":
                return True
            if state == "UNKNOWN_HELD" and leg in {"margin", "leverage"} and setup_only and not filled:
                # No entry was sent, so an unknown setup write is not exposure.
                return True
            if attempt_id in cleared and leg in _REDUCING_LEGS:
                return True
            if attempt_id in cleared and owned_fill <= eps:
                return True
            if state != "ABORTED":
                return False
            never_sent = (
                row["dispatch_signed_ts_ms"] is None
                and int(row["planned_used"] or 0) == 0
                and owned_fill <= eps
            )
            if never_sent:
                return True
            if leg in _ENTRY_LEGS:
                return owned_fill <= eps
            return True

        entry_done = bool(entry_rows) and all(_row_done(row) for row in entry_rows)
        all_done = bool(attempt_rows) and all(_row_done(row) for row in attempt_rows)
        untouched = not attempt_rows and intent_id not in ref_intents and intent_id not in by_intent_fills
        if permanent:
            phase = "FLAT"
        elif untouched:
            created = int(plan["created_at_ms"])
            expired = now_ms is not None and now_ms - created >= resolved.plan_no_attempt_ttl_s * _MS_PER_S
            phase = "FLAT" if expired else "PLANNED"
        elif entry_done and open_qty > eps:
            phase = "OPEN"
        elif entry_done and open_qty <= eps and all_done:
            phase = "FLAT"
        elif (
            not entry_rows
            and open_qty <= eps
            and attempt_rows
            and all(str(row["leg"]) in {"margin", "leverage"} for row in attempt_rows)
            and all(_row_done(row) or str(row["state"]) == "UNKNOWN_HELD" for row in attempt_rows)
            and intent_id not in by_intent_fills
        ):
            # Margin or leverage finished, or stayed unknown, and no entry was
            # sent. The plan is no longer untouched, so the no-attempt TTL
            # cannot free the slot. Settle still applies.
            phase = "FLAT"
        else:
            phase = "WORKING"
        if not permanent and phase == "FLAT" and (pending or hold or contradicted):
            phase = "WORKING"
        overlay = pending or hold or contradicted
        # A permanent close drops the position. A maybe-sent or held attempt
        # still reserves the exposure floor, so symbol scope cannot hide it.
        if permanent and (pending or hold):
            held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            held_margin = Decimal("0")
            held_slot = 0
            held_algo = 0
            signed = Decimal("0")
        elif permanent or phase == "FLAT":
            held_risk = Decimal("0")
            held_margin = Decimal("0")
            held_slot = 0
            held_algo = 0
            signed = Decimal("0")
        else:
            # HOLD, PENDING, and contradicted keep max(plan, filled plan).
            # OPEN then follows the exposure setting.
            if overlay:
                held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            elif phase == "OPEN" and resolved.open_exposure == "proportional":
                held_risk = planned_risk * open_qty / planned_qty
            elif phase == "OPEN":
                held_risk = planned_risk
            elif entry == 0:
                held_risk = planned_risk
            else:
                held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            held_margin = Decimal(str(plan["planned_margin"]))
            held_slot = _ONE
            held_algo = int(plan["planned_algo_slots"])
            signed = Decimal("0") if external else (open_qty if side == "long" else -open_qty)
        exposure += held_risk
        algo_slots += held_algo
        signed_by_symbol[symbol] = signed_by_symbol.get(symbol, Decimal("0")) + signed
        intents.append(
            IntentView(
                intent_id,
                symbol,
                side,
                phase,
                pending,
                hold,
                derived,
                latched,
                contradicted,
                external,
                overfill,
                conflict,
                open_qty,
                signed,
                held_risk,
                held_margin,
                held_slot,
                held_algo,
            )
        )
    contradicted_symbols = {item.symbol for item in intents if item.contradicted}
    contradicted_symbols.update(orphan_symbols)
    quick_orders = frozenset(
        (str(row["symbol"]), str(row["exchange_id"]))
        for row in refs
        if str(row["kind"]) == "regular"
        and str(row["intent_id"]) in plan_ids
        and str(row["intent_id"]) not in closed_ids
    )
    quick_algos = frozenset(
        (str(row["symbol"]), str(row["exchange_id"]))
        for row in refs
        if str(row["kind"]) == "algo"
        and str(row["intent_id"]) in plan_ids
        and str(row["intent_id"]) not in closed_ids
    )
    return (
        tuple(intents),
        tuple(signed_by_symbol.items()),
        exposure,
        algo_slots,
        gross,
        fee_bad,
        frozenset(unresolved),
        frozenset(contradicted_symbols),
        quick_orders,
        quick_algos,
    )


def _note_generation_flat(
    conn: sqlite3.Connection,
    view: LedgerView,
    settings: LedgerSettings,
    *,
    venue: str,
    now_ms: int,
    floor_symbols: frozenset[str],
    read_symbols: frozenset[str],
) -> None:
    """Stamp a flat episode, and complete it only after a real floor read.

    ``losses_complete`` is written only when this reconcile read the symbol
    from its generation floor at or after ``flat_seen + ledflat``. An active
    reference conflict does not record it. Leaving FLAT closes the episode
    so the next flat observation starts again.
    """
    episodes = _episodes(conn, venue)
    settle_ms = settings.flat_settle_s * _MS_PER_S
    for intent in view.intents:
        episode = episodes.get(intent.intent_id, _Episode())
        if intent.phase != "FLAT":
            if episode.seen_ms is not None and not episode.left:
                append_event_in_tx(
                    conn,
                    kind="generation_flat",
                    now_ms=now_ms,
                    venue=venue,
                    symbol=intent.symbol,
                    intent_id=intent.intent_id,
                    detail={"op": "flat_left"},
                )
            continue
        if episode.seen_ms is None or episode.left:
            append_event_in_tx(
                conn,
                kind="generation_flat",
                now_ms=now_ms,
                venue=venue,
                symbol=intent.symbol,
                intent_id=intent.intent_id,
                detail={"op": "flat_seen"},
            )
            continue
        if episode.complete:
            continue
        if intent.ref_conflict:
            continue
        if now_ms - episode.seen_ms < settle_ms:
            continue
        if intent.symbol not in floor_symbols or intent.symbol not in read_symbols:
            continue
        append_event_in_tx(
            conn,
            kind="generation_flat",
            now_ms=now_ms,
            venue=venue,
            symbol=intent.symbol,
            intent_id=intent.intent_id,
            detail={"op": "losses_complete"},
        )


def _sync_quarantine(
    conn: sqlite3.Connection,
    view: LedgerView,
    settings: LedgerSettings,
    *,
    venue: str,
    now_ms: int,
    alert: AlertHook | None,
) -> None:
    for intent in view.intents:
        if intent.derived and not intent.latched:
            append_event_in_tx(
                conn,
                kind="quarantine_on",
                now_ms=now_ms,
                venue=venue,
                symbol=intent.symbol,
                intent_id=intent.intent_id,
                detail={"op": "enter"},
            )
            _alert(alert, "quarantine", "enter", intent.symbol)
        elif settings.quarantine_mode == "derived" and intent.latched and not intent.derived:
            append_event_in_tx(
                conn,
                kind="quarantine_off",
                now_ms=now_ms,
                venue=venue,
                symbol=intent.symbol,
                intent_id=intent.intent_id,
                detail={"op": "clear"},
            )
            _alert(alert, "quarantine", "clear", intent.symbol)


def _tracked_symbols(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    *,
    now_ms: int | None,
) -> set[str]:
    """Symbols admit and repair still read.

    A flat generation stays until ``losses_complete``. An active reference
    conflict stays after that record, so the account-wide check keeps running
    whether or not settlement has completed. ``RELEASED_OPEN`` and any intent
    with an open cleanup obligation stay tracked whatever the ledger says.
    """
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    episodes = _episodes(conn, venue)
    names = set(view.unresolved_symbols)
    for intent in view.intents:
        if (
            intent.ref_conflict
            or intent.phase != "FLAT"
            or _settling(intent.phase, intent.intent_id, episodes)
        ):
            names.add(intent.symbol)
    released = conn.execute(
        """
        SELECT DISTINCT symbol FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND state='RELEASED_OPEN'
        """,
        (venue, account_fp),
    ).fetchall()
    for row in released:
        names.add(str(row["symbol"]))
    # A cleanup obligation keeps the symbol under watch in any lifecycle, including
    # an OPEN intent whose zero-residual mixed exit outlived ``losses_complete``.
    from jarvise_assist.quick_live.protect_contract import obligation_symbols

    names.update(obligation_symbols(conn, venue, account_fp))
    return names


def _hedge(snap: _Snap) -> bool:
    for position in snap.positions:
        if _position_side(position) != _BOTH:
            return True
    return False


def _bound_position(snap: _Snap, symbol: str) -> Decimal | None:
    bound = snap.bounds.get(symbol)
    if bound is None:
        return None
    return bound.position_amt


def _account_position(snap: _Snap, symbol: str) -> Decimal:
    total = Decimal("0")
    for position in snap.positions:
        if str(position.symbol).upper() == symbol:
            total += _position_amt(position)
    return total


def _clean(
    conn: sqlite3.Connection, snap: _Snap, view: LedgerView, *, venue: str, account: str, symbol: str
) -> str | None:
    bound_amt = _bound_position(snap, symbol)
    if bound_amt is None or bound_amt != 0:
        return "symbol_not_exclusive"
    if _account_position(snap, symbol) != bound_amt:
        return "symbol_not_exclusive"
    for order in snap.orders:
        if _order_symbol(order) == symbol:
            return "symbol_not_exclusive"
    for algo in snap.algos:
        if _order_symbol(algo) == symbol:
            return "symbol_not_exclusive"
    for intent in view.intents:
        if intent.symbol == symbol and intent.phase != "FLAT":
            return "busy"
    if quick_symbol_busy_in_tx(conn, venue, account, symbol):
        return "busy"
    return None


def _price_main(
    snap: _Snap, view: LedgerView, symbol: str, settings: LedgerSettings
) -> LedgerResult | tuple[Decimal, Decimal]:
    del settings
    main_risk = Decimal("0")
    for order in snap.orders:
        name = _order_symbol(order)
        if name == "":
            return LedgerResult(False, "main_unpriced")
        if name == symbol:
            continue
        order_id = _id_text(order.get("orderId", order.get("order_id")))
        if order_id != "" and (name, order_id) in view.quick_orders:
            continue
        if _reducing_order(order):
            continue
        if "risk_u" not in order:
            return LedgerResult(False, "main_unpriced")
        parsed = _decimal(str(order["risk_u"]), signed=False)
        if parsed is None:
            return LedgerResult(False, "main_unpriced")
        main_risk += parsed
    held: dict[str, Decimal] = {}
    for position in snap.positions:
        name = str(position.symbol).upper()
        if name == "":
            return LedgerResult(False, "main_unpriced")
        if name == symbol:
            continue
        held[name] = held.get(name, Decimal("0")) + _position_amt(position)
    for name, qty in held.items():
        if qty == 0:
            continue
        quick = view.open_qty(name)
        if qty == quick:
            continue
        figure = snap.figures.get(name)
        if figure is None:
            return LedgerResult(False, "main_unpriced")
        main_risk += figure * _abs(qty - quick) / _abs(qty)
    main_algo = Decimal("0")
    for algo in snap.algos:
        name = _order_symbol(algo)
        if name == "":
            return LedgerResult(False, "main_unpriced")
        if name == symbol:
            continue
        algo_id = _id_text(algo.get("algoId", algo.get("algo_id")))
        if algo_id != "" and (name, algo_id) in view.quick_algos:
            continue
        effect = _algo_effect(algo)
        if effect == "ambiguous":
            return LedgerResult(False, "main_unpriced")
        if effect == "opening":
            if "risk_u" not in algo:
                return LedgerResult(False, "main_unpriced")
            parsed = _decimal(str(algo["risk_u"]), signed=False)
            if parsed is None:
                return LedgerResult(False, "main_unpriced")
            main_risk += parsed
        main_algo += Decimal("1")
    return main_risk, main_algo


def _blocked(view: LedgerView, settings: LedgerSettings, symbol: str, *, pending: bool) -> bool:
    if pending:
        if settings.unresolved_scope == "account":
            return bool(view.unresolved_symbols)
        return symbol in view.unresolved_symbols
    if settings.quarantine_scope == "account":
        return bool(view.contradicted_symbols)
    return symbol in view.contradicted_symbols


def _decide(
    conn: sqlite3.Connection,
    snap: _Snap,
    view: LedgerView,
    bundle: _Bundle,
    settings: LedgerSettings,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    intent_id: str,
    now_wall_ms: int,
    now_mono_ms: int,
    purpose: Purpose,
    windows: tuple[RateWindow, ...],
    snap_ms: int,
    on_locked: Callable[[], None] | None,
    equity: Decimal | None,
    policy_writes: object,
) -> LedgerResult:
    if _blocked(view, settings, symbol, pending=True):
        return LedgerResult(False, "unresolved_attempt")
    if _blocked(view, settings, symbol, pending=False):
        return LedgerResult(False, "exposure_quarantine")
    if view.fee_incomplete:
        return LedgerResult(False, "fee_incomplete")
    if _hedge(snap):
        return LedgerResult(False, "hedge_mode")
    clean = _clean(conn, snap, view, venue=venue, account=account_fp, symbol=symbol)
    if clean is not None:
        return LedgerResult(False, clean)
    hot = rate_block_reason(conn, venue, now_wall_ms)
    if hot is not None:
        return LedgerResult(False, hot)
    budget = _budget_block(conn, venue, windows, settings, now_wall_ms)
    if budget is not None:
        return LedgerResult(False, budget)
    priced = _price_main(snap, view, symbol, settings)
    if isinstance(priced, LedgerResult):
        return priced
    main_risk, main_algo = priced
    if settings.shared_admission == "enforced":
        held = main_hold_for_quick(
            conn,
            venue=venue,
            account_fp=account_fp,
            unit=bundle.unit,
            now_ms=now_wall_ms,
            snap_ms=snap_ms,
        )
        if held is None:
            return LedgerResult(False, "shared_unavailable")
        held_risk, held_algo = held
        main_risk += held_risk
        main_algo += Decimal(held_algo)
    from jarvise_assist.quick_live.day_record import assess_policy

    # Caller ``risk_cap_u`` is not the day cap. The frozen day record is.
    refused = assess_policy(
        conn,
        view,
        bundle_unit=bundle.unit,
        bundle_risk=bundle.risk,
        bundle_side=bundle.side,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        now_ms=now_wall_ms,
        equity=equity,
        settings=settings,
        writes=policy_writes,  # type: ignore[arg-type]
    )
    if isinstance(refused, LedgerResult):
        return refused
    if settings.account_risk_cap_u is not None:
        account_used = main_risk + Decimal(settings.main_headroom_risk_u) + view.quick_exposure + bundle.risk
        if account_used > settings.account_risk_cap_u:
            return LedgerResult(False, "account_cap")
    algo_used = (
        main_algo
        + Decimal(settings.main_headroom_algo)
        + Decimal(settings.algo_headroom)
        + Decimal(view.quick_algo)
        + Decimal(bundle.algo_slots)
    )
    if algo_used > Decimal(settings.algo_cap):
        return LedgerResult(False, "algo_cap")
    grant = acquire_symbol_lease_in_tx(
        conn,
        venue,
        account_fp,
        symbol,
        holder,
        now_wall_ms,
        now_mono_ms,
        purpose=purpose,
        confirm_if_held=True,
    )
    if not grant.ok:
        return LedgerResult(False, grant.reason, grant.epoch)
    bound = snap.bounds[symbol]
    insert_plan_in_tx(
        conn,
        intent_id=intent_id,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        side=bundle.side,
        planned_qty=_text_amount(bundle.qty),
        planned_risk_u=_text_amount(bundle.risk),
        planned_margin=_text_amount(bundle.margin),
        planned_algo_slots=bundle.algo_slots,
        unit_usdt=_text_amount(bundle.unit),
        generation_start_trade_id=bound.trade_s,
        now_ms=now_wall_ms,
    )
    _record_windows(conn, venue, windows, now_wall_ms, add_cost=True)
    if on_locked is not None:
        on_locked()
    return LedgerResult(True, "admitted", grant.epoch)


def _symbols_for(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    extra: set[str],
    *,
    now_ms: int | None,
) -> tuple[str, ...] | LedgerResult:
    names = _tracked_symbols(conn, venue, account_fp, settings, now_ms=now_ms) | extra
    if len(names) > settings.reconcile_max_symbols:
        return LedgerResult(False, "reconcile_budget")
    return tuple(sorted(names))


def _marks(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbols: tuple[str, ...]
) -> dict[str, tuple[tuple[str, int | None, int | None, int | None], ...]]:
    return {symbol: _watermark_tuple(conn, venue, account_fp, symbol) for symbol in symbols}


def _marks_moved(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    seen: Mapping[str, tuple[tuple[str, int | None, int | None, int | None], ...]],
) -> bool:
    for symbol, marks in seen.items():
        if _watermark_tuple(conn, venue, account_fp, symbol) != marks:
            return True
    return False


def _store_incomes(
    conn: sqlite3.Connection,
    incomes: tuple[_IncomeRow, ...],
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> None:
    for row in incomes:
        _insert_income(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=row.symbol,
            tran_id=row.tran_id,
            amount=row.amount,
            event_ts=row.time_ms,
            now_ms=now_ms,
        )


def _plan_exists(conn: sqlite3.Connection, intent_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_intent_plan WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    return row is not None


def admit_quick_entry(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    now_wall_ms: int,
    now_mono_ms: int,
    proposal: Proposal,
    reader: LedgerReader,
    purpose: Purpose = "entry",
    rate_windows: tuple[RateWindow, ...] = (),
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
    on_before_lock: Callable[[int], None] | None = None,
    on_locked: Callable[[], None] | None = None,
    paper_claim: object | None = None,
) -> LedgerResult:
    """Admit one Quick plan. Facts commit even when the savepoint refuses.

    The generation start is this admission's own bound trade id. Live venue is
    refused before any read. ``on_before_lock`` runs after the pre-read.
    ``on_locked`` runs inside the savepoint after the plan insert.
    ``paper_claim`` is the fixture-only paper fill step. Omit it to keep the
    plan-only paper and demo admit path.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    holder_s = _text(holder, "holder")
    intent_s = _text(proposal.intent_id, "intent_id")
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    if venue_s == "live":
        return LedgerResult(False, "live_admission_unavailable")
    parts = _proposal_parts(proposal)
    if isinstance(parts, LedgerResult):
        return parts
    if paper_claim is not None:
        if venue_s != "paper" or not isinstance(paper_claim, PaperClaim):
            return LedgerResult(False, "paper_claim_venue")
        if paper_claim.preview_id != intent_s:
            return LedgerResult(False, "preview_mismatch")
        refused = evaluate_paper_claim_prelock(
            conn,
            paper_claim,
            symbol=symbol_s,
            now_ms=wall,
            qty=parts.qty,
            side=parts.side,
            risk=parts.risk,
            margin=parts.margin,
            unit=parts.unit,
        )
        if refused is not None:
            return LedgerResult(False, refused)
    for window in rate_windows:
        _check_window(window)
    for index in range(resolved.retry_max):
        symbols = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
        if isinstance(symbols, LedgerResult):
            return symbols
        seen = _marks(conn, venue_s, account_s, symbols)
        floors = _generation_floors(conn, venue_s, account_s, symbols, resolved, now_ms=wall)
        # Admission clock, sampled before this attempt's exchange read.
        exchange_snap_ms = wall
        snap = _read_account(
            reader,
            resolved,
            symbols=symbols,
            marks=seen,
            floors=floors,
            check_age=True,
            include_income=True,
            resolve_children=_child_resolver(
                conn,
                reader,
                venue=venue_s,
                account_fp=account_s,
                symbols=symbols,
                now_ms=wall,
                settings=resolved,
                marks=seen,
                floors=floors,
            ),
        )
        if isinstance(snap, LedgerResult):
            return snap
        gaps = _position_gaps(snap, symbols)
        if gaps and index + 1 < resolved.retry_max:
            continue
        # A gap on the symbol being admitted is the same refusal as any other.
        # Equal quantity with a newer updateTime is not this generation.
        if gaps:
            return LedgerResult(False, "position_disagreement")
        from jarvise_assist.quick_live.day_record import (
            PolicyWrites,
            persist_policy_writes,
            read_admission_equity,
        )

        equity = read_admission_equity(reader)
        policy_writes = PolicyWrites()
        if on_before_lock is not None:
            on_before_lock(index)
        try:
            with _ledger_tx(conn, resolved):
                if _marks_moved(conn, venue_s, account_s, seen):
                    raise _WatermarkConflict()
                fresh = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
                if isinstance(fresh, LedgerResult):
                    return fresh
                if any(name not in snap.bounds for name in fresh):
                    raise _WatermarkConflict()
                if _plan_exists(conn, intent_s):
                    return LedgerResult(False, "duplicate")
                reason = _run_facts(
                    conn,
                    snap,
                    [],
                    venue=venue_s,
                    account_fp=account_s,
                    now_ms=wall,
                    settings=resolved,
                    alert=alert,
                    store_income=True,
                    children=snap.children,
                    floor_symbols=frozenset(name for name, start in floors.items() if start is not None),
                )
                if reason is not None:
                    return LedgerResult(False, reason)
                view = project(conn, venue_s, account_s, resolved, now_ms=wall)
                conn.execute("SAVEPOINT decide")
                decided = _decide(
                    conn,
                    snap,
                    view,
                    parts,
                    resolved,
                    venue=venue_s,
                    account_fp=account_s,
                    symbol=symbol_s,
                    holder=holder_s,
                    intent_id=intent_s,
                    now_wall_ms=wall,
                    now_mono_ms=mono,
                    purpose=purpose,
                    windows=rate_windows,
                    snap_ms=exchange_snap_ms,
                    on_locked=on_locked,
                    equity=equity,
                    policy_writes=policy_writes,
                )
                if not decided.ok:
                    conn.execute("ROLLBACK TO decide")
                    # The day record and the streak lock stay. The plan does not.
                    persist_policy_writes(conn, policy_writes)
                    return decided
                if paper_claim is not None:
                    if not isinstance(paper_claim, PaperClaim) or decided.epoch is None:
                        conn.execute("ROLLBACK TO decide")
                        persist_policy_writes(conn, policy_writes)
                        return LedgerResult(False, "paper_claim")
                    claimed = apply_paper_claim_in_tx(
                        conn,
                        paper_claim,
                        account_fp=account_s,
                        symbol=symbol_s,
                        holder=holder_s,
                        epoch=decided.epoch,
                        qty=parts.qty,
                        side=parts.side,
                        generation_start_trade_id=snap.bounds[symbol_s].trade_s,
                        now_ms=wall,
                        risk=parts.risk,
                        margin=parts.margin,
                        unit=parts.unit,
                    )
                    if claimed is not None:
                        conn.execute("ROLLBACK TO decide")
                        persist_policy_writes(conn, policy_writes)
                        return LedgerResult(False, claimed)
                    # The entry holder is done. Guard restore must be able to take the lease.
                    conn.execute(
                        """
                        UPDATE assist_quick_lease
                        SET holder_id=NULL, expires_at_ms=NULL, expires_mono_ms=NULL, released_at_ms=?
                        WHERE venue=? AND account_fp=? AND symbol=? AND epoch=?
                        """,
                        (wall, venue_s, account_s, symbol_s, decided.epoch),
                    )
                conn.execute("RELEASE decide")
                persist_policy_writes(conn, policy_writes)
                return decided
        except _WatermarkConflict:
            continue
        except LedgerIoError:
            _rollback_quietly(conn)
            _alert(alert, "reader_io", "admit")
            return LedgerResult(False, "reader_io")
        except sqlite3.Error:
            _rollback_quietly(conn)
            _alert(alert, "db", "admit")
            return LedgerResult(False, "db_failed")
    return LedgerResult(False, "watermark")


def _status_text(payload: Mapping[str, Any]) -> str | None:
    raw = payload.get("status", payload.get("algoStatus"))
    if type(raw) is not str or raw.strip() == "":
        return None
    return raw.strip().upper()


def _deferred(conn: sqlite3.Connection, attempt_id: str, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE attempt_id=? AND kind='resolve_defer'
        ORDER BY id DESC
        LIMIT 1
        """,
        (attempt_id,),
    ).fetchone()
    if row is None or row["detail_json"] is None:
        return False
    try:
        detail = json.loads(str(row["detail_json"]))
    except json.JSONDecodeError:
        return False
    if type(detail) is not dict:
        return False
    nxt = detail.get("next_ms")
    return type(nxt) is int and nxt > now_ms


def _defer_detail(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    try:
        detail = json.loads(str(raw))
    except json.JSONDecodeError:
        return {}
    if type(detail) is not dict:
        return {}
    return detail


def _parent_skipped(
    conn: sqlite3.Connection,
    attempt_id: str,
    algo_id: str,
    now_ms: int,
    *,
    force: bool,
) -> bool:
    """Skip a childless parent that is terminal, or still inside the query gap.

    The latest parent mark wins. ``force`` is an unexplained order in the
    observed trade prefix. It does not override a parent already seen terminal
    without a child.
    """
    row = conn.execute(
        """
        SELECT op, next_ms FROM assist_quick_parent_mark
        WHERE attempt_id=? AND algo_id=?
        """,
        (attempt_id, algo_id),
    ).fetchone()
    if row is not None:
        if str(row["op"]) == "parent_terminal":
            return True
        nxt = row["next_ms"]
        return type(nxt) is int and int(nxt) > now_ms and not force
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE attempt_id=? AND kind='resolve_defer'
        ORDER BY id
        """,
        (attempt_id,),
    ).fetchall()
    terminal = False
    throttled = False
    for event in rows:
        detail = _defer_detail(event["detail_json"])
        if detail.get("algo_id") != algo_id:
            continue
        if detail.get("op") == "parent_terminal":
            terminal = True
        nxt = detail.get("next_ms")
        if detail.get("op") == "parent_query" and type(nxt) is int and nxt > now_ms:
            throttled = True
    if terminal:
        return True
    return throttled and not force


def _trade_order_ids(bound: BoundRead) -> set[str]:
    return {trade.order_id for trade in bound.trades if trade.order_id != ""}


def _child_resolver(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    now_ms: int,
    settings: LedgerSettings,
    marks: Mapping[str, tuple[tuple[str, int | None, int | None, int | None], ...]],
    floors: Mapping[str, int | None],
) -> Callable[[dict[str, BoundRead]], tuple[_ChildFact, ...] | LedgerResult]:
    """Bind the account read to one child lookup. The lookup runs after the bind."""

    def _resolve(bounds: dict[str, BoundRead]) -> tuple[_ChildFact, ...] | LedgerResult:
        return _resolve_algo_children(
            conn,
            reader,
            venue=venue,
            account_fp=account_fp,
            symbols=symbols,
            bounds=bounds,
            now_ms=now_ms,
            settings=settings,
            marks=marks,
            floors=floors,
        )

    return _resolve


def _resolve_algo_children(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    bounds: dict[str, BoundRead],
    now_ms: int,
    settings: LedgerSettings,
    marks: Mapping[str, tuple[tuple[str, int | None, int | None, int | None], ...]],
    floors: Mapping[str, int | None],
) -> tuple[_ChildFact, ...] | LedgerResult:
    """Query childless algo parents against the trades already observed.

    A child must be in the trade prefix only when the algo status is executed
    and the prefix contains an order id Quick does not own. Otherwise the ref
    is attached and the reconcile continues. One rebind is tried before
    ``ownership_unexplained``.
    """
    wanted = set(symbols)
    parents: dict[tuple[str, str], tuple[str, str]] = {}
    for row in conn.execute(
        """
        SELECT symbol, exchange_id, attempt_id, intent_id
        FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=? AND kind='algo'
        """,
        (venue, account_fp),
    ):
        symbol = str(row["symbol"])
        if symbol not in wanted:
            continue
        parents[(symbol, str(row["exchange_id"]))] = (str(row["attempt_id"]), str(row["intent_id"]))
    for row in conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, exchange_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
          AND exchange_order_id LIKE 'algo:%'
          AND state != 'ABORTED'
          AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
        """,
        (venue, account_fp),
    ):
        symbol = str(row["symbol"])
        parsed = _split_stored_id(row["exchange_order_id"])
        if parsed is None or parsed[0] != "algo" or symbol not in wanted:
            continue
        parents.setdefault((symbol, parsed[1]), (str(row["attempt_id"]), str(row["intent_id"])))
    if not parents:
        return ()
    known = {
        (str(row["symbol"]), str(row["exchange_id"]))
        for row in conn.execute(
            """
            SELECT symbol, exchange_id FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND kind='regular'
            """,
            (venue, account_fp),
        )
    }
    owned = {
        (str(row["symbol"]), str(row["parent_exchange_id"]), str(row["attempt_id"]))
        for row in conn.execute(
            """
            SELECT symbol, parent_exchange_id, attempt_id
            FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND role='algo_child'
              AND parent_exchange_id IS NOT NULL
            """,
            (venue, account_fp),
        )
        if row["parent_exchange_id"] is not None
    }
    forced: set[str] = set()
    for symbol, bound in bounds.items():
        for order_id in _trade_order_ids(bound):
            if (symbol, order_id) not in known:
                forced.add(symbol)
                break
    found: list[_ChildFact] = []
    for (symbol, algo_id), (attempt_id, intent_id) in parents.items():
        if (symbol, algo_id, attempt_id) in owned:
            continue
        if _parent_skipped(conn, attempt_id, algo_id, now_ms, force=symbol in forced):
            continue
        _guard("query_algo_order")
        payload = reader.query_algo_order(symbol=symbol, algo_id=algo_id, client_algo_id=None)
        child = _child_order_id(payload)
        status = None if payload is None else _status_text(payload)
        current = bounds.get(symbol)
        seen_ids = set() if current is None else _trade_order_ids(current)
        executed = status in _ALGO_EXECUTED
        unknown = symbol in forced
        if executed and unknown and child != "" and child not in seen_ids:
            rebound = _bind_symbol(
                reader,
                symbol=symbol,
                retries=settings.snapshot_pair_retries,
                last_known=_last_known(marks[symbol]),
                generation_start=floors.get(symbol),
                max_pages=settings.trade_pages_max,
            )
            if isinstance(rebound, LedgerResult):
                return rebound
            bounds[symbol] = rebound
            seen_ids = _trade_order_ids(rebound)
            if child not in seen_ids:
                return LedgerResult(False, "ownership_unexplained")
        if executed and unknown and child == "":
            return LedgerResult(False, "ownership_unexplained")
        found.append((symbol, algo_id, attempt_id, intent_id, payload))
    return tuple(found)


def _lookup_attempts(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    now_ms: int,
) -> list[tuple[sqlite3.Row, Mapping[str, Any] | None]]:
    """Query maybe-sent attempts that still have no id. Not inside a transaction."""
    wanted = set(symbols)
    rows = conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, leg, client_order_id, state
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
          AND leg != 'cancel'
          AND state != 'ABORTED'
          AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
          AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
          AND (
                dispatch_signed_ts_ms IS NOT NULL
                OR planned_used != 0
                OR state IN ('SENT', 'ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD', 'TERMINAL')
              )
          AND NOT EXISTS (
                SELECT 1 FROM assist_quick_order_ref AS ref
                WHERE ref.attempt_id = assist_quick_attempt.attempt_id
              )
        """,
        (venue, account_fp),
    ).fetchall()
    found: list[tuple[sqlite3.Row, Mapping[str, Any] | None]] = []
    for row in rows:
        symbol = str(row["symbol"])
        if symbol not in wanted:
            continue
        if _deferred(conn, str(row["attempt_id"]), now_ms):
            continue
        client = str(row["client_order_id"] or "")
        if str(row["leg"]) in _ALGO_LEGS:
            _guard("query_algo_order")
            payload = reader.query_algo_order(symbol=symbol, client_algo_id=client)
        else:
            _guard("query_order")
            payload = reader.query_order(symbol=symbol, orig_client_order_id=client)
        found.append((row, payload))
    return found


def _apply_lookup(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    payload: Mapping[str, Any] | None,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    settings: LedgerSettings,
) -> None:
    attempt_id = str(row["attempt_id"])
    symbol = str(row["symbol"])
    if payload is None:
        append_event_in_tx(
            conn,
            kind="resolve_defer",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            intent_id=str(row["intent_id"]),
            attempt_id=attempt_id,
            detail={"op": "not_found", "next_ms": now_ms + settings.resolve_retry_s * _MS_PER_S},
        )
        return
    algo = str(row["leg"]) in _ALGO_LEGS
    if algo:
        exchange_id = _id_text(payload.get("algoId", payload.get("algo_id")))
        kind = "algo"
    else:
        exchange_id = _id_text(payload.get("orderId", payload.get("order_id")))
        kind = "regular"
    if exchange_id == "":
        append_event_in_tx(
            conn,
            kind="resolve_defer",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            intent_id=str(row["intent_id"]),
            attempt_id=attempt_id,
            detail={"op": "blank_id", "next_ms": now_ms + settings.resolve_retry_s * _MS_PER_S},
        )
        return
    role = "adopted" if attempt_id.startswith("adopt-") else "created"
    attach_ref_in_tx(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        kind=kind,
        exchange_id=exchange_id,
        attempt_id=attempt_id,
        intent_id=str(row["intent_id"]),
        role=role,
        now_ms=now_ms,
    )
    if algo:
        actual = _child_order_id(payload)
        if actual != "":
            attach_ref_in_tx(
                conn,
                venue=venue,
                account_fp=account_fp,
                symbol=symbol,
                kind="regular",
                exchange_id=actual,
                attempt_id=attempt_id,
                intent_id=str(row["intent_id"]),
                role="algo_child",
                now_ms=now_ms,
                parent_exchange_id=exchange_id,
            )
    status = _status_text(payload)
    if status in TERMINAL_STATUSES or status in ACCEPTED_STATUSES:
        ingest_outcome_in_tx(
            conn,
            attempt_id,
            OutcomeView(status=status),
            now_ms=now_ms,
        )


def _run_facts(
    conn: sqlite3.Connection,
    snap: _Snap,
    lookups: list[tuple[sqlite3.Row, Mapping[str, Any] | None]],
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    settings: LedgerSettings,
    alert: AlertHook | None,
    store_income: bool,
    children: tuple[_ChildFact, ...] = (),
    floor_symbols: frozenset[str] = frozenset(),
) -> str | None:
    for row, payload in lookups:
        _apply_lookup(
            conn, row, payload, venue=venue, account_fp=account_fp, now_ms=now_ms, settings=settings
        )
    reason: str | None = None
    for bound in snap.bounds.values():
        found = reconcile_symbol_in_tx(
            conn,
            bound,
            venue=venue,
            account_fp=account_fp,
            now_ms=now_ms,
            server_ms=snap.ended_ms,
            settings=settings,
            children=children,
        )
        if found is not None and reason is None:
            reason = found
    if store_income:
        _store_incomes(conn, snap.incomes, venue=venue, account_fp=account_fp, now_ms=now_ms)
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    _note_generation_flat(
        conn,
        view,
        settings,
        venue=venue,
        now_ms=now_ms,
        floor_symbols=floor_symbols,
        read_symbols=frozenset(snap.bounds),
    )
    _sync_quarantine(conn, view, settings, venue=venue, now_ms=now_ms, alert=alert)
    return reason


def ingest_fills(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    reader: LedgerReader,
    now_ms: int,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Reconcile one symbol's fills. Same path as admit, without a plan insert."""
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    wall = _ms(now_ms, "now_ms")
    for index in range(resolved.retry_max):
        symbols = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
        if isinstance(symbols, LedgerResult):
            return symbols
        seen = _marks(conn, venue_s, account_s, symbols)
        floors = _generation_floors(conn, venue_s, account_s, symbols, resolved, now_ms=wall)
        snap = _read_account(
            reader,
            resolved,
            symbols=symbols,
            marks=seen,
            floors=floors,
            check_age=False,
            include_income=False,
            resolve_children=_child_resolver(
                conn,
                reader,
                venue=venue_s,
                account_fp=account_s,
                symbols=symbols,
                now_ms=wall,
                settings=resolved,
                marks=seen,
                floors=floors,
            ),
        )
        if isinstance(snap, LedgerResult):
            return snap
        gaps = _position_gaps(snap, symbols)
        if gaps and index + 1 < resolved.retry_max:
            continue
        if gaps:
            return LedgerResult(False, "position_disagreement")
        try:
            with _ledger_tx(conn, resolved):
                if _marks_moved(conn, venue_s, account_s, seen):
                    raise _WatermarkConflict()
                fresh = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
                if isinstance(fresh, LedgerResult):
                    return fresh
                if any(name not in snap.bounds for name in fresh):
                    raise _WatermarkConflict()
                reason = _run_facts(
                    conn,
                    snap,
                    [],
                    venue=venue_s,
                    account_fp=account_s,
                    now_ms=wall,
                    settings=resolved,
                    alert=alert,
                    store_income=False,
                    children=snap.children,
                    floor_symbols=frozenset(name for name, start in floors.items() if start is not None),
                )
            if reason is not None:
                _alert(alert, reason, "ingest_fills", reason)
                return LedgerResult(False, reason)
            return LedgerResult(True, "ingested")
        except _WatermarkConflict:
            continue
        except LedgerIoError:
            _rollback_quietly(conn)
            _alert(alert, "reader_io", "ingest_fills")
            return LedgerResult(False, "reader_io")
        except sqlite3.Error:
            _rollback_quietly(conn)
            _alert(alert, "db", "ingest_fills")
            return LedgerResult(False, "db_failed")
    return LedgerResult(False, "watermark")


def repair_ledger(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    reader: LedgerReader,
    now_ms: int,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Reconcile the named symbols plus anything the projection still tracks.

    An empty ``symbols`` tuple reconciles only what is still tracked. Attempts
    that may have been sent and still have no order ref are queried before the
    transaction. A missing order is deferred, not aborted.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    wall = _ms(now_ms, "now_ms")
    named = {_symbol(symbol) for symbol in symbols}
    for index in range(resolved.retry_max):
        universe = _symbols_for(conn, venue_s, account_s, resolved, named, now_ms=wall)
        if isinstance(universe, LedgerResult):
            return universe
        lookups = _lookup_attempts(
            conn, reader, venue=venue_s, account_fp=account_s, symbols=universe, now_ms=wall
        )
        seen = _marks(conn, venue_s, account_s, universe)
        floors = _generation_floors(conn, venue_s, account_s, universe, resolved, now_ms=wall)
        snap = _read_account(
            reader,
            resolved,
            symbols=universe,
            marks=seen,
            floors=floors,
            check_age=True,
            include_income=True,
            resolve_children=_child_resolver(
                conn,
                reader,
                venue=venue_s,
                account_fp=account_s,
                symbols=universe,
                now_ms=wall,
                settings=resolved,
                marks=seen,
                floors=floors,
            ),
        )
        if isinstance(snap, LedgerResult):
            return snap
        gaps = _position_gaps(snap, universe)
        if gaps and index + 1 < resolved.retry_max:
            continue
        if gaps:
            return LedgerResult(False, "position_disagreement")
        try:
            with _ledger_tx(conn, resolved):
                if _marks_moved(conn, venue_s, account_s, seen):
                    raise _WatermarkConflict()
                fresh = _symbols_for(conn, venue_s, account_s, resolved, named, now_ms=wall)
                if isinstance(fresh, LedgerResult):
                    return fresh
                if any(name not in snap.bounds for name in fresh):
                    raise _WatermarkConflict()
                reason = _run_facts(
                    conn,
                    snap,
                    lookups,
                    venue=venue_s,
                    account_fp=account_s,
                    now_ms=wall,
                    settings=resolved,
                    alert=alert,
                    store_income=True,
                    children=snap.children,
                    floor_symbols=frozenset(name for name, start in floors.items() if start is not None),
                )
                pending = bool(project(conn, venue_s, account_s, resolved, now_ms=wall).unresolved_symbols)
            if reason is not None:
                _alert(alert, reason, "repair", reason)
                return LedgerResult(False, reason)
            if pending:
                return LedgerResult(True, "pending")
            return LedgerResult(True, "repaired")
        except _WatermarkConflict:
            continue
        except LedgerIoError:
            _rollback_quietly(conn)
            _alert(alert, "reader_io", "repair")
            return LedgerResult(False, "reader_io")
        except sqlite3.Error:
            _rollback_quietly(conn)
            _alert(alert, "db", "repair")
            return LedgerResult(False, "db_failed")
    return LedgerResult(False, "watermark")


def book_income(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    income: Income,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Store one funding fact. Whether it counts is decided by ``project``."""
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(income.symbol)
    tran = _text(income.tran_id, "tran_id")
    if _decimal(income.amount, signed=True) is None:
        return LedgerResult(False, "income_incomplete")
    wall = _ms(now_ms, "now_ms")
    event_ts = _ms(income.event_ts_ms, "event_ts_ms")
    try:
        with _ledger_tx(conn, resolved):
            _insert_income(
                conn,
                venue=venue_s,
                account_fp=account_s,
                symbol=symbol_s,
                tran_id=tran,
                amount=income.amount,
                event_ts=event_ts,
                now_ms=wall,
            )
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(True, "booked")


def unresolved_confirm(attempt_id: str) -> str:
    """Exact owner confirm text for ``clear_unresolved_attempt``. Not a threshold."""
    return f"clear-unresolved:{attempt_id}"


def external_confirm(symbol: str) -> str:
    """Exact owner confirm text for ``clear_external_ownership``. Not a threshold."""
    return f"clear-external:{_symbol(symbol)}"


def algo_child_confirm(attempt_id: str, exchange_id: str) -> str:
    """Exact owner confirm text for ``clear_algo_child_conflict``. Not a threshold."""
    attempt = _text(attempt_id, "attempt_id")
    exchange = _text(exchange_id, "exchange_id")
    return f"clear-algo-child:{attempt}:{exchange}"


def generation_closed(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when an external settle permanently closed this plan.

    Dispatch refuses every leg of a closed generation, including cancel and a
    risk-reducing leg. Fail closed: the order is priced as Main, and nothing
    sends on a generation the owner has given up. The check matches
    projection: only a settle whose detail parses counts.
    """
    intent = _text(intent_id, "intent_id")
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind='external_settle'
        ORDER BY id
        """,
        (intent,),
    ).fetchall()
    return any(_parse_settle(row) is not None for row in rows)


def plan_expired(
    conn: sqlite3.Connection,
    intent_id: str,
    *,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> bool:
    """True when this plan's no-attempt TTL has elapsed.

    A plan with an attempt, a ref, or a fill does not expire. Dispatch of an
    expired plan is refused, so the plan does not become WORKING again.
    """
    resolved = resolve_ledger_settings(settings, conn)
    intent = _text(intent_id, "intent_id")
    wall = _ms(now_ms, "now_ms")
    row = conn.execute(
        "SELECT created_at_ms FROM assist_quick_intent_plan WHERE intent_id=?",
        (intent,),
    ).fetchone()
    if row is None:
        return False
    attempt = conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE intent_id=? LIMIT 1",
        (intent,),
    ).fetchone()
    if attempt is not None:
        return False
    ref = conn.execute(
        "SELECT 1 FROM assist_quick_order_ref WHERE intent_id=? LIMIT 1",
        (intent,),
    ).fetchone()
    if ref is not None:
        return False
    fill = conn.execute(
        "SELECT 1 FROM assist_quick_fill WHERE intent_id=? LIMIT 1",
        (intent,),
    ).fetchone()
    if fill is not None:
        return False
    return wall - int(row["created_at_ms"]) >= resolved.plan_no_attempt_ttl_s * _MS_PER_S


def list_unresolved_attempts(conn: sqlite3.Connection) -> tuple[dict[str, str], ...]:
    """Maybe-sent attempts with no order ref and no owner clear. No secrets."""
    rows = conn.execute(
        """
        SELECT attempt_id, intent_id, venue, symbol, leg, state
        FROM assist_quick_attempt
        WHERE leg != 'cancel'
          AND state != 'ABORTED'
          AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
          AND (
                dispatch_signed_ts_ms IS NOT NULL
                OR planned_used != 0
                OR state IN ('SENT', 'ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD', 'TERMINAL')
              )
          AND NOT EXISTS (
                SELECT 1 FROM assist_quick_order_ref AS ref
                WHERE ref.attempt_id = assist_quick_attempt.attempt_id
              )
          AND NOT EXISTS (
                SELECT 1 FROM assist_quick_event AS event
                WHERE event.attempt_id = assist_quick_attempt.attempt_id
                  AND event.kind = 'owner_clear'
              )
        ORDER BY created_at_ms, attempt_id
        """
    ).fetchall()
    return tuple(
        {
            "attempt_id": str(row["attempt_id"]),
            "intent_id": str(row["intent_id"]),
            "venue": str(row["venue"]),
            "symbol": str(row["symbol"]),
            "leg": str(row["leg"]),
            "state": str(row["state"]),
        }
        for row in rows
    )


def clear_unresolved_attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    confirm: str,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Stop one stuck maybe-sent attempt from blocking admission.

    ``confirm`` must equal ``unresolved_confirm(attempt_id)``. A mismatch writes
    nothing. The attempt state is not changed, and this path does not send or
    retry an order. One ``owner_clear`` event is appended.
    """
    attempt = _text(attempt_id, "attempt_id")
    if confirm != unresolved_confirm(attempt):
        return LedgerResult(False, "confirm")
    resolved = resolve_ledger_settings(settings, conn)
    wall = _ms(now_ms, "now_ms")
    try:
        with _ledger_tx(conn, resolved):
            row = conn.execute(
                """
                SELECT attempt_id, intent_id, venue, symbol, leg, state, terminal_outcome,
                       planned_used, dispatch_signed_ts_ms
                FROM assist_quick_attempt WHERE attempt_id=?
                """,
                (attempt,),
            ).fetchone()
            if row is None:
                return LedgerResult(False, "missing")
            ref = conn.execute(
                "SELECT 1 FROM assist_quick_order_ref WHERE attempt_id=?",
                (attempt,),
            ).fetchone()
            if ref is not None or not _maybe_sent(row):
                return LedgerResult(False, "not_unresolved")
            prior = conn.execute(
                """
                SELECT 1 FROM assist_quick_event
                WHERE attempt_id=? AND kind='owner_clear'
                """,
                (attempt,),
            ).fetchone()
            if prior is not None:
                return LedgerResult(True, "cleared")
            append_event_in_tx(
                conn,
                kind="owner_clear",
                now_ms=wall,
                venue=str(row["venue"]),
                symbol=str(row["symbol"]),
                intent_id=str(row["intent_id"]),
                attempt_id=attempt,
                detail={
                    "op": "clear_unresolved",
                    "confirm": confirm,
                    "prior_state": str(row["state"]),
                    "prior_leg": str(row["leg"]),
                    "prior_outcome": (
                        None if row["terminal_outcome"] is None else str(row["terminal_outcome"])
                    ),
                },
            )
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(True, "cleared")


def _clear_flat_block(snap: _Snap, symbol: str) -> str | None:
    """Why this symbol is not a flat one-way account with no open orders.

    ``None`` when it is. Hedge mode nets to zero and is still not flat.
    """
    if _hedge(snap):
        return "not_flat"
    bound = snap.bounds.get(symbol)
    if bound is None or bound.position_amt != 0 or _account_position(snap, symbol) != 0:
        return "not_flat"
    if symbol in _position_gaps(snap, (symbol,)):
        return "position_disagreement"
    for order in snap.orders:
        if _order_symbol(order) == symbol:
            return "open_orders"
    for algo in snap.algos:
        if _order_symbol(algo) == symbol:
            return "open_orders"
    return None


def _symbol_trade_ids(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> set[int]:
    rows = conn.execute(
        """
        SELECT trade_id FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    return {int(row["trade_id"]) for row in rows}


def _snapshot_unstored(snap: _Snap, symbol: str, stored: set[int]) -> bool:
    bound = snap.bounds.get(symbol)
    if bound is None:
        return True
    return any(trade.trade_id not in stored for trade in bound.trades)


def _same_side_add_after(fills: list[sqlite3.Row], symbol: str, side: str, hit_id: int) -> bool:
    """True when an unattributed fill after the hit adds to Quick's side."""
    sign = Decimal("1") if side == "long" else Decimal("-1")
    for fill in fills:
        if str(fill["symbol"]) != symbol or fill["intent_id"] is not None:
            continue
        if int(fill["trade_id"]) <= hit_id:
            continue
        qty = Decimal(str(fill["qty_signed"]))
        if qty * sign > 0:
            return True
    return False


def clear_external_ownership(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    confirm: str,
    now_ms: int,
    reader: LedgerReader | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Permanently close one Quick generation after an external flatten.

    ``confirm`` must equal ``external_confirm(symbol)``. A mismatch writes
    nothing and does not read. With no reader, the result is ``reader_required``
    and nothing is written. The read runs before ``BEGIN IMMEDIATE``.

    Clear is allowed only when this symbol is flat on the fresh bound read and
    the account read, the account is not in hedge mode, no reference conflict
    is open, and there is no open regular or algo order. A same-side
    unattributed fill after the hit refuses. Trade ids above the generation
    floor are stored, and a count above
    ``quick_ledger_settle_known_ids_max`` refuses. Anything else writes
    nothing. ``cleared`` means the symbol left quarantine. A repeat is
    ``already_cleared``. A closed generation that is still quarantined is
    ``settlement_contradicted`` and is not released. The ack closes the whole
    generation. A later fill inside that cutoff, or a new fill on this intent,
    re-quarantines it and does not return the quantity. No order is sent.
    """
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    if confirm != external_confirm(symbol_s):
        return LedgerResult(False, "confirm")
    if reader is None:
        return LedgerResult(False, "reader_required")
    resolved = resolve_ledger_settings(settings, conn)
    wall = _ms(now_ms, "now_ms")
    try:
        for _index in range(resolved.retry_max):
            symbols = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
            if isinstance(symbols, LedgerResult):
                return symbols
            seen = _marks(conn, venue_s, account_s, symbols)
            floors = _generation_floors(conn, venue_s, account_s, symbols, resolved, now_ms=wall)
            snap = _read_account(
                reader,
                resolved,
                symbols=symbols,
                marks=seen,
                floors=floors,
                check_age=True,
                include_income=False,
            )
            if isinstance(snap, LedgerResult):
                return snap
            try:
                with _ledger_tx(conn, resolved):
                    if _marks_moved(conn, venue_s, account_s, seen):
                        raise _WatermarkConflict()
                    return _ack_external_close(
                        conn,
                        snap,
                        venue=venue_s,
                        account_fp=account_s,
                        symbol=symbol_s,
                        confirm=confirm,
                        now_ms=wall,
                        settings=resolved,
                    )
            except _WatermarkConflict:
                continue
            except _ClearNotReleased:
                return LedgerResult(False, "settlement_contradicted")
    except LedgerIoError:
        _rollback_quietly(conn)
        return LedgerResult(False, "reader_io")
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(False, "watermark")


def _ack_external_close(
    conn: sqlite3.Connection,
    snap: _Snap,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    confirm: str,
    now_ms: int,
    settings: LedgerSettings,
) -> LedgerResult:
    """Write the permanent close, or refuse without writing. Caller holds the transaction."""
    prior_view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    symbol_intents = [item for item in prior_view.intents if item.symbol == symbol]
    if not symbol_intents:
        return LedgerResult(False, "missing")
    if any(item.ref_conflict for item in symbol_intents):
        return LedgerResult(False, "ref_conflict")
    hits = [item for item in symbol_intents if item.external]
    stored_ids = _symbol_trade_ids(conn, venue, account_fp, symbol)
    through = max(stored_ids) if stored_ids else 0
    previous = conn.execute(
        """
        SELECT event.detail_json AS detail_json
        FROM assist_quick_event AS event
        JOIN assist_quick_intent_plan AS plan ON plan.intent_id = event.intent_id
        WHERE event.kind='owner_clear'
          AND event.symbol=?
          AND (event.venue=? OR event.venue IS NULL)
          AND plan.venue=?
          AND plan.account_fp=?
          AND plan.symbol=?
        ORDER BY event.id
        """,
        (symbol, venue, venue, account_fp, symbol),
    ).fetchall()
    acked = 0
    for event in previous:
        detail = _event_detail(event["detail_json"])
        if detail.get("op") != "clear_external":
            continue
        stored = detail.get("through_trade_id")
        if type(stored) is int and stored > acked:
            acked = stored
    if not hits:
        if acked > 0 and through <= acked:
            if symbol in prior_view.contradicted_symbols:
                return LedgerResult(False, "settlement_contradicted")
            return LedgerResult(False, "already_cleared")
        return LedgerResult(False, "not_contradicted")
    blocked = _clear_flat_block(snap, symbol)
    if blocked is not None:
        return LedgerResult(False, blocked)
    if _snapshot_unstored(snap, symbol, stored_ids):
        return LedgerResult(False, "stale_facts")
    plans = {str(row["intent_id"]): row for row in _plan_rows(conn, venue, account_fp)}
    fills = _fills(conn, venue, account_fp)
    frozen_rules = _frozen_rules(conn, venue)
    prepared: list[tuple[str, list[int]]] = []
    for hit in hits:
        plan = plans.get(hit.intent_id)
        if plan is None:
            return LedgerResult(False, "not_contradicted")
        hit_id = _external_hit_id(
            plan,
            fills,
            acked,
            settings.qty_epsilon,
            rule=frozen_rules.get(hit.intent_id, settings.reduction_alloc),
        )
        if hit_id is None:
            return LedgerResult(False, "not_contradicted")
        if _same_side_add_after(fills, symbol, hit.side, hit_id):
            return LedgerResult(False, "external_after_hit")
        floor = int(plan["generation_start_trade_id"])
        known = sorted(trade_id for trade_id in stored_ids if trade_id > floor)
        if len(known) > settings.settle_known_ids_max:
            return LedgerResult(False, "known_ids")
        prepared.append((hit.intent_id, known))
    prior_state = "contradicted" if symbol in prior_view.contradicted_symbols else "clear"
    for intent_id, known in prepared:
        detail_body: dict[str, object] = {
            "op": "clear_external",
            "confirm": confirm,
            "prior_state": prior_state,
            "through_trade_id": through,
            "boundary_ts_ms": now_ms,
            "known_trade_ids": known,
            "symbol": symbol,
            "account_fp": account_fp,
        }
        append_event_in_tx(
            conn,
            kind="owner_clear",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            intent_id=intent_id,
            detail=detail_body,
        )
        settle_body = dict(detail_body)
        settle_body["op"] = "external_settle"
        append_event_in_tx(
            conn,
            kind="external_settle",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            intent_id=intent_id,
            detail=settle_body,
        )
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    _sync_quarantine(conn, view, settings, venue=venue, now_ms=now_ms, alert=None)
    if symbol in view.contradicted_symbols:
        raise _ClearNotReleased()
    return LedgerResult(True, "cleared")


def clear_algo_child_conflict(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    exchange_id: str,
    confirm: str,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Stop one permanent algo-child conflict from blocking its intent.

    ``confirm`` must equal ``algo_child_confirm(attempt_id, exchange_id)``.
    A mismatch writes nothing. The order ref is not changed, no order is sent,
    and a second call does not append another event.
    """
    attempt = _text(attempt_id, "attempt_id")
    exchange = _text(exchange_id, "exchange_id")
    if confirm != algo_child_confirm(attempt, exchange):
        return LedgerResult(False, "confirm")
    resolved = resolve_ledger_settings(settings, conn)
    wall = _ms(now_ms, "now_ms")
    try:
        with _ledger_tx(conn, resolved):
            row = conn.execute(
                """
                SELECT attempt_id, intent_id, venue, account_fp, symbol
                FROM assist_quick_attempt WHERE attempt_id=?
                """,
                (attempt,),
            ).fetchone()
            if row is None:
                return LedgerResult(False, "missing")
            conflict = conn.execute(
                """
                SELECT detail_json FROM assist_quick_event
                WHERE attempt_id=? AND kind='contradiction'
                ORDER BY id
                """,
                (attempt,),
            ).fetchall()
            matched = False
            for event in conflict:
                detail = _event_detail(event["detail_json"])
                if (
                    detail.get("op") == "ref_conflict"
                    and detail.get("role") == "algo_child"
                    and detail.get("exchange_id") == exchange
                ):
                    matched = True
                    break
            if not matched:
                return LedgerResult(False, "not_conflict")
            prior = conn.execute(
                """
                SELECT detail_json FROM assist_quick_event
                WHERE attempt_id=? AND kind='owner_clear'
                ORDER BY id
                """,
                (attempt,),
            ).fetchall()
            for event in prior:
                detail = _event_detail(event["detail_json"])
                if detail.get("op") == "clear_algo_child" and detail.get("exchange_id") == exchange:
                    return LedgerResult(True, "cleared")
            append_event_in_tx(
                conn,
                kind="owner_clear",
                now_ms=wall,
                venue=str(row["venue"]),
                symbol=str(row["symbol"]),
                intent_id=str(row["intent_id"]),
                attempt_id=attempt,
                detail={
                    "op": "clear_algo_child",
                    "confirm": confirm,
                    "exchange_id": exchange,
                    "account_fp": str(row["account_fp"]),
                },
            )
            view = project(conn, str(row["venue"]), str(row["account_fp"]), resolved, now_ms=wall)
            _sync_quarantine(conn, view, resolved, venue=str(row["venue"]), now_ms=wall, alert=None)
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(True, "cleared")


def tracked_symbols(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings | None = None,
    *,
    now_ms: int,
) -> frozenset[str]:
    """Symbols repair still reads. Same membership as ``_tracked_symbols``."""
    resolved = resolve_ledger_settings(settings, conn)
    return frozenset(_tracked_symbols(conn, venue, account_fp, resolved, now_ms=now_ms))


def active_ref_conflicts(
    attempts: list[sqlite3.Row],
    refs: list[sqlite3.Row],
    events: list[sqlite3.Row],
) -> set[str]:
    """Intents whose contested id is still owned by another attempt.

    Same result as the private helper. Callers outside the ledger use this name.
    """
    return _active_ref_conflicts(attempts, refs, events)
