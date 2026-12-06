"""Quick resource ledger.

Facts are the only persisted ledger state: plans, order refs, fills, and
funding rows. Exposure, slots, margin, cash, and the Main share are a pure
``project`` of those facts inside every deciding transaction. Admit, fill
ingest, and repair all call ``reconcile_symbol_in_tx``. Nothing is moved,
consumed, or released.

Exchange reads happen before ``BEGIN IMMEDIATE``. A refusal after the facts
are written rolls back only the ``decide`` savepoint (plan, lease, rate
cost). A client call or a database error rolls the whole transaction back.

``quick_ledger_shared_admission`` does not hook Main. A live admit fails
closed in both ``observe`` and ``enforced`` (reason ``live_admission_unavailable``)
before any read. Demo and paper are unchanged.

Policy numbers live in the inert registry. The literals below are not
thresholds: ``0`` empty sentinel, ``1`` unit step (one trade id, one read
page, one slot), ``60`` seconds per minute, ``100`` percent base, ``1000``
milliseconds per second (also the userTrades page length, a transport
batch), ``418`` and ``429`` HTTP limit statuses, ``-1003`` Binance
too-many-requests.

A tracked symbol re-reads user trades from its plan's generation start,
including an explicit ``0``. A first-seen symbol (no plan and no trade
cursor) passes ``from_id=None`` so the venue returns its recent window.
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
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from jarvise_assist.quick_live.fence import (
    ACCEPTED_STATUSES,
    ENTRY_LEGS,
    TERMINAL_STATUSES,
    OutcomeView,
    load_inert_overrides,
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
_PROJECT_CACHE: ContextVar[dict[tuple[object, ...], LedgerView] | None] = ContextVar(
    "quick_ledger_project", default=None
)
_ENTRY_LEGS = ENTRY_LEGS
_REDUCING_LEGS = frozenset({"sl", "tp1", "tp2", "close", "trim"})
_ALGO_LEGS = frozenset({"sl", "tp1", "tp2"})
_MAYBE_STATES = frozenset({"SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD", "TERMINAL"})
_DONE_STATES = frozenset({"TERMINAL", "ABORTED"})
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "SETTLE_PENDING"})
_BOTH = "BOTH"

AlertHook = Callable[[str, dict[str, str]], None]


class LedgerIoError(RuntimeError):
    """A client read was attempted while a ledger transaction is open."""

    def __init__(self, method: str) -> None:
        self.method = method
        super().__init__(f"client call inside ledger transaction: {method}")


class _WatermarkConflict(Exception):
    """Stored watermarks moved between the pre-read and the write lock."""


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

    def query_order(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any] | None: ...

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
    """One injected limit window. ``interval_s`` is never fetched live."""

    scope: str
    scope_id: str
    kind: str
    interval_s: int
    limit_value: int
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
            cache_token = _PROJECT_CACHE.set({})
            try:
                yield conn
            finally:
                _PROJECT_CACHE.reset(cache_token)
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
    if type(raw) is int and raw >= 0:
        return str(raw)
    if type(raw) is str:
        text = raw.strip()
        if text.startswith(_ALGO_PREFIX) or text == "":
            return ""
        if text.isascii() and text.isdigit():
            return text
    return ""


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

    A tracked symbol re-reads from ``generation_start``, and ``0`` is passed
    explicitly. A first-seen symbol (no plan, no cursor) passes ``None``.
    A missing cursor never becomes ``from_id=0``.
    """
    if generation_start is not None:
        return generation_start
    if last_known == 0:
        return None
    return last_known


def _generation_floors(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbols: tuple[str, ...]
) -> dict[str, int | None]:
    floors: dict[str, int | None] = {}
    for symbol in symbols:
        row = conn.execute(
            """
            SELECT MIN(generation_start_trade_id) AS start_id
            FROM assist_quick_intent_plan
            WHERE venue=? AND account_fp=? AND symbol=?
            """,
            (venue, account_fp, symbol),
        ).fetchone()
        if row is None or row["start_id"] is None:
            floors[symbol] = None
        else:
            floors[symbol] = int(row["start_id"])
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


def _read_account(
    reader: LedgerReader,
    settings: LedgerSettings,
    *,
    symbols: tuple[str, ...],
    marks: Mapping[str, tuple[tuple[str, int | None, int | None, int | None], ...]],
    floors: Mapping[str, int | None],
    check_age: bool,
    include_income: bool,
) -> _Snap | LedgerResult:
    """Clock, then every symbol, then the account lists. No transaction."""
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
    return _Snap(started, ended, bounds, orders, algos, positions, incomes, figures)


def _entry_cap(limit_value: int, settings: LedgerSettings) -> int:
    """Entries may use ``(100 - protect)%`` of the Quick weight budget."""
    quick_budget = limit_value * settings.weight_budget_pct // _PCT
    keep = _PCT - settings.protect_reserve_pct
    return quick_budget * keep // _PCT


def _check_window(window: RateWindow) -> None:
    if window.scope not in {"ip", "account"}:
        raise ValueError("scope")
    if window.kind not in {"ip_weight", "account_orders"}:
        raise ValueError("kind")
    if type(window.interval_s) is not int or window.interval_s <= 0:
        raise ValueError("interval_s")
    if type(window.limit_value) is not int or window.limit_value <= 0:
        raise ValueError("limit_value")
    if type(window.used) is not int or window.used < 0:
        raise ValueError("used")
    if type(window.cost) is not int or window.cost < 0:
        raise ValueError("cost")
    _text(window.scope_id, "scope_id")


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
    if row is None or row["window_start_ms"] is None:
        return window.used, now_ms
    start = int(row["window_start_ms"])
    if now_ms - start >= window.interval_s * _MS_PER_S:
        return window.used, now_ms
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
        _check_window(window)
    try:
        with _ledger_tx(conn, resolved):
            for window in windows:
                row = _rate_row(conn, venue_s, window)
                delay = _limit_delay_ms(resolved, row, ban=banned, retry_after_s=retry_after_s, now_ms=wall)
                until = wall + delay
                used, start = _window_used(row, window, wall)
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


def _maybe_sent(row: sqlite3.Row) -> bool:
    if str(row["leg"]) == "cancel" or str(row["state"]) == "ABORTED":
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
        actual = _id_text(algo.get("actualOrderId", algo.get("actual_order_id")))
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


def _apply_algo_child(
    conn: sqlite3.Connection,
    item: tuple[str, str, str, str, Mapping[str, Any] | None],
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> None:
    """Persist a proven execution child. The caller holds the transaction."""
    symbol, algo_id, attempt_id, intent_id, payload = item
    if payload is None:
        return
    reported = _id_text(payload.get("algoId", payload.get("algo_id")))
    if reported != "" and reported != algo_id:
        return
    actual = _id_text(payload.get("actualOrderId", payload.get("actual_order_id")))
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


def reconcile_symbol_in_tx(
    conn: sqlite3.Connection,
    bound: BoundRead,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    server_ms: int,
    settings: LedgerSettings,
    children: tuple[tuple[str, str, str, str, Mapping[str, Any] | None], ...] = (),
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
    start_row = conn.execute(
        """
        SELECT MIN(generation_start_trade_id) AS start_id
        FROM assist_quick_intent_plan
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    plan_start = None if start_row is None or start_row["start_id"] is None else int(start_row["start_id"])
    # A plan checks fills after its generation start. The first sight of a flat
    # symbol (no plan, no cursor, position 0) anchors at trade_s and does not
    # treat the venue's recent window as lifetime history. Any other read with
    # no plan still requires every stored fill to explain the position.
    cursor = _trade_cursor(conn, venue, account_fp, symbol)
    if plan_start is not None:
        total = _stored_qty(conn, venue, account_fp, symbol, start=plan_start, end=bound.trade_s)
        history_ok = _abs(total - bound.position_amt) <= settings.qty_epsilon
    elif cursor is None and bound.position_amt == 0:
        history_ok = True
    else:
        total = _stored_qty(conn, venue, account_fp, symbol, start=None, end=bound.trade_s)
        history_ok = _abs(total - bound.position_amt) <= settings.qty_epsilon
    if not history_ok:
        reason: str | None = "position_mismatch"
    else:
        view = project(conn, venue, account_fp, settings, now_ms=now_ms)
        quick = view.open_qty(symbol)
        if bound.position_amt == 0 and _abs(quick) > settings.qty_epsilon:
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
                   asset_price, event_ts_ms, intent_id, leg
            FROM assist_quick_fill
            WHERE venue=? AND account_fp=?
            ORDER BY event_ts_ms, trade_id
            """,
            (venue, account_fp),
        )
    )


def _open_at(fills: list[sqlite3.Row], ts: int, eps: Decimal) -> bool:
    entry = Decimal("0")
    exit_qty = Decimal("0")
    for fill in fills:
        if int(fill["event_ts_ms"]) > ts or fill["leg"] is None:
            continue
        qty = _abs(Decimal(str(fill["qty_signed"])))
        leg = str(fill["leg"])
        if leg in _ENTRY_LEGS:
            entry += qty
        elif leg in _REDUCING_LEGS:
            exit_qty += qty
    return entry - exit_qty > eps


def _funding_loss(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings,
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
) -> Decimal:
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
    total = Decimal("0")
    for row in rows:
        amount = Decimal(str(row["amount"]))
        if amount >= 0:
            continue
        symbol = str(row["symbol"])
        when = int(row["exchange_event_ts_ms"])
        owned = [plan for plan in plans if str(plan["symbol"]) == symbol]
        if not owned:
            continue
        earliest = min(int(plan["created_at_ms"]) for plan in owned)
        if when < earliest:
            continue
        if settings.funding_attribution == "symbol_all":
            total -= amount
            continue
        for plan in owned:
            if _open_at(by_intent.get(str(plan["intent_id"]), []), when, settings.qty_epsilon):
                total -= amount
                break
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


def project(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings | None = None,
    *,
    now_ms: int | None = None,
) -> LedgerView:
    """Pure projection of stored facts. Does not write and does not call the client.

    Inside a ledger transaction the result is reused until a write changes
    ``total_changes`` or ``now_ms`` changes. ``now_ms`` is the clock for the
    no-attempt plan TTL. ``None`` does not expire a plan.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    cache = _PROJECT_CACHE.get()
    cache_key = (
        id(conn),
        venue_s,
        account_s,
        conn.total_changes,
        now_ms,
        resolved.qty_epsilon,
        resolved.quarantine_mode,
        resolved.open_exposure,
        resolved.funding_attribution,
        resolved.plan_no_attempt_ttl_s,
    )
    if cache is not None and cache_key in cache:
        return cache[cache_key]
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
    view = LedgerView(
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
    if cache is not None:
        cache[cache_key] = view
    return view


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

    A historical contradiction event only names the contested id. Current refs
    decide whether that claim is still unresolved. A canonical ref of the
    complaining attempt clears it.
    """
    owners: dict[tuple[str, str, str], str] = {}
    canonical: set[str] = set()
    for ref in refs:
        owners[(str(ref["symbol"]), str(ref["kind"]), str(ref["exchange_id"]))] = str(ref["attempt_id"])
        if str(ref["role"]) in {"created", "adopted"}:
            canonical.add(str(ref["attempt_id"]))
    latest: dict[str, sqlite3.Row] = {}
    for event in events:
        if str(event["kind"]) != "contradiction" or event["attempt_id"] is None:
            continue
        latest[str(event["attempt_id"])] = event
    intent_of = {str(row["attempt_id"]): str(row["intent_id"]) for row in attempts}
    found: set[str] = set()
    for attempt_id, event in latest.items():
        if attempt_id in canonical:
            continue
        detail = _event_detail(event["detail_json"])
        if detail.get("op") != "ref_conflict":
            continue
        kind = detail.get("kind")
        exchange_id = detail.get("exchange_id")
        symbol = None if event["symbol"] is None else str(event["symbol"])
        if type(kind) is not str or type(exchange_id) is not str or symbol is None:
            continue
        owner = owners.get((symbol, kind, exchange_id))
        if owner is None or owner == attempt_id:
            continue
        intent = intent_of.get(attempt_id)
        if intent is None and event["intent_id"] is not None:
            intent = str(event["intent_id"])
        if intent is not None:
            found.add(intent)
    return found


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
        WHERE kind IN ('contradiction', 'quarantine_on', 'quarantine_off', 'owner_clear')
          AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue_s,),
    ).fetchall()
    latch: dict[str, str] = {}
    cleared: set[str] = set()
    for event in events:
        kind = str(event["kind"])
        if kind == "owner_clear" and event["attempt_id"] is not None:
            cleared.add(str(event["attempt_id"]))
            continue
        if event["intent_id"] is None or kind == "contradiction":
            continue
        latch[str(event["intent_id"])] = kind
    ref_conflicts = _active_ref_conflicts(list(attempts), list(refs), list(events))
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
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent_fills.setdefault(str(fill["intent_id"]), []).append(fill)
    plan_ids = {str(plan["intent_id"]) for plan in plans}
    orphan_symbols: set[str] = set()
    for fill in fills:
        if fill["intent_id"] is not None and str(fill["intent_id"]) not in plan_ids:
            orphan_symbols.add(str(fill["symbol"]))
    intents: list[IntentView] = []
    signed_by_symbol: dict[str, Decimal] = {}
    exposure = Decimal("0")
    algo_slots = 0
    gross = _funding_loss(conn, venue_s, account_s, resolved, plans, fills)
    fee_bad = False
    for plan in plans:
        intent_id = str(plan["intent_id"])
        symbol = str(plan["symbol"])
        side = str(plan["side"])
        planned_qty = Decimal(str(plan["planned_qty"]))
        planned_risk = Decimal(str(plan["planned_risk_u"]))
        entry = Decimal("0")
        exit_qty = Decimal("0")
        for fill in by_intent_fills.get(intent_id, []):
            if fill["leg"] is None:
                continue
            qty = _abs(Decimal(str(fill["qty_signed"])))
            leg = str(fill["leg"])
            if leg in _ENTRY_LEGS:
                entry += qty
            elif leg in _REDUCING_LEGS:
                exit_qty += qty
            loss, bad = _fee_loss(fill)
            gross += loss
            if bad:
                fee_bad = True
        open_qty = entry - exit_qty
        attempt_rows = by_intent_attempts.get(intent_id, [])
        pending = any(
            _maybe_sent(row)
            and str(row["attempt_id"]) not in ref_attempts
            and str(row["attempt_id"]) not in cleared
            for row in attempt_rows
        )
        hold = intent_state.get(intent_id) in _HOLD_STATES or any(
            str(row["state"]) == "UNKNOWN_HELD" and str(row["attempt_id"]) not in cleared
            for row in attempt_rows
        )
        derived = exit_qty > entry + eps or intent_id in ref_conflicts
        latched = latch.get(intent_id) == "quarantine_on"
        if resolved.quarantine_mode == "sticky":
            contradicted = derived or latched
        else:
            contradicted = derived
        entry_rows = [row for row in attempt_rows if str(row["leg"]) in _ENTRY_LEGS]

        def _row_done(row: sqlite3.Row, filled: Decimal = entry) -> bool:
            state = str(row["state"])
            if str(row["attempt_id"]) in cleared and filled <= eps:
                return True
            if state == "TERMINAL":
                return True
            if state != "ABORTED":
                return False
            if str(row["leg"]) in _ENTRY_LEGS:
                return filled <= eps
            return True

        entry_done = bool(entry_rows) and all(_row_done(row) for row in entry_rows)
        all_done = bool(attempt_rows) and all(_row_done(row) for row in attempt_rows)
        untouched = not attempt_rows and intent_id not in ref_intents and intent_id not in by_intent_fills
        if untouched:
            created = int(plan["created_at_ms"])
            expired = now_ms is not None and now_ms - created >= resolved.plan_no_attempt_ttl_s * _MS_PER_S
            phase = "FLAT" if expired else "PLANNED"
        elif entry_done and open_qty > eps:
            phase = "OPEN"
        elif entry_done and open_qty <= eps and all_done:
            phase = "FLAT"
        else:
            phase = "WORKING"
        if phase == "FLAT" and (pending or hold or contradicted):
            phase = "WORKING"
        overlay = pending or hold or contradicted
        if phase == "FLAT":
            held_risk = Decimal("0")
            held_margin = Decimal("0")
            held_slot = 0
            held_algo = 0
            signed = Decimal("0")
        else:
            # HOLD, PENDING, unresolved, and contradicted keep the full plan
            # before any proportional OPEN reduction.
            if overlay:
                held_risk = planned_risk
            elif phase == "OPEN" and resolved.open_exposure == "proportional":
                held_risk = planned_risk * open_qty / planned_qty
            elif phase == "OPEN":
                held_risk = planned_risk
            elif entry == 0:
                held_risk = planned_risk
            else:
                filled = planned_risk * entry / planned_qty
                held_risk = planned_risk if planned_risk > filled else filled
            held_margin = Decimal(str(plan["planned_margin"]))
            held_slot = _ONE
            held_algo = int(plan["planned_algo_slots"])
            signed = open_qty if side == "long" else -open_qty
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
        (str(row["symbol"]), str(row["exchange_id"])) for row in refs if str(row["kind"]) == "regular"
    )
    quick_algos = frozenset(
        (str(row["symbol"]), str(row["exchange_id"])) for row in refs if str(row["kind"]) == "algo"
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
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)
    names = set(view.unresolved_symbols)
    for intent in view.intents:
        if intent.phase != "FLAT":
            names.add(intent.symbol)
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
    on_locked: Callable[[], None] | None,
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
    gross_u = view.gross_loss_usdt / bundle.unit
    if gross_u + view.quick_exposure + bundle.risk > bundle.cap:
        return LedgerResult(False, "day_cap")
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
) -> LedgerResult:
    """Admit one Quick plan. Facts commit even when the savepoint refuses.

    The generation start is this admission's own bound trade id. Live venue is
    refused before any read. ``on_before_lock`` runs after the pre-read.
    ``on_locked`` runs inside the savepoint after the plan insert.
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
    for window in rate_windows:
        _check_window(window)
    for index in range(resolved.retry_max):
        symbols = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
        if isinstance(symbols, LedgerResult):
            return symbols
        children = _lookup_algo_children(conn, reader, venue=venue_s, account_fp=account_s, symbols=symbols)
        seen = _marks(conn, venue_s, account_s, symbols)
        floors = _generation_floors(conn, venue_s, account_s, symbols)
        snap = _read_account(
            reader,
            resolved,
            symbols=symbols,
            marks=seen,
            floors=floors,
            check_age=True,
            include_income=True,
        )
        if isinstance(snap, LedgerResult):
            return snap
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
                    children=children,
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
                    on_locked=on_locked,
                )
                if not decided.ok:
                    conn.execute("ROLLBACK TO decide")
                    return decided
                conn.execute("RELEASE decide")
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


def _lookup_algo_children(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
) -> tuple[tuple[str, str, str, str, Mapping[str, Any] | None], ...]:
    """Query known algo parents whose execution child is still unresolved.

    Runs before ``BEGIN IMMEDIATE``. A parent is known from an algo ref or from
    a stored ``algo:`` id. Triggered algos that have left the open list are
    included.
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
    found: list[tuple[str, str, str, str, Mapping[str, Any] | None]] = []
    for (symbol, algo_id), (attempt_id, intent_id) in parents.items():
        if (symbol, algo_id, attempt_id) in owned:
            continue
        _guard("query_algo_order")
        payload = reader.query_algo_order(symbol=symbol, algo_id=algo_id, client_algo_id=None)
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
        actual = _id_text(payload.get("actualOrderId", payload.get("actual_order_id")))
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
    children: tuple[tuple[str, str, str, str, Mapping[str, Any] | None], ...] = (),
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
    for _index in range(resolved.retry_max):
        symbols = _symbols_for(conn, venue_s, account_s, resolved, {symbol_s}, now_ms=wall)
        if isinstance(symbols, LedgerResult):
            return symbols
        children = _lookup_algo_children(conn, reader, venue=venue_s, account_fp=account_s, symbols=symbols)
        seen = _marks(conn, venue_s, account_s, symbols)
        floors = _generation_floors(conn, venue_s, account_s, symbols)
        snap = _read_account(
            reader,
            resolved,
            symbols=symbols,
            marks=seen,
            floors=floors,
            check_age=False,
            include_income=False,
        )
        if isinstance(snap, LedgerResult):
            return snap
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
                    children=children,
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

    Attempts that may have been sent and still have no order ref are queried
    before the transaction. A missing order is deferred, not aborted.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    wall = _ms(now_ms, "now_ms")
    if not symbols:
        raise ValueError("symbols")
    named = {_symbol(symbol) for symbol in symbols}
    for _index in range(resolved.retry_max):
        universe = _symbols_for(conn, venue_s, account_s, resolved, named, now_ms=wall)
        if isinstance(universe, LedgerResult):
            return universe
        lookups = _lookup_attempts(
            conn, reader, venue=venue_s, account_fp=account_s, symbols=universe, now_ms=wall
        )
        children = _lookup_algo_children(conn, reader, venue=venue_s, account_fp=account_s, symbols=universe)
        seen = _marks(conn, venue_s, account_s, universe)
        floors = _generation_floors(conn, venue_s, account_s, universe)
        snap = _read_account(
            reader,
            resolved,
            symbols=universe,
            marks=seen,
            floors=floors,
            check_age=True,
            include_income=True,
        )
        if isinstance(snap, LedgerResult):
            return snap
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
                    children=children,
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
                detail={"op": "clear_unresolved"},
            )
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")
    return LedgerResult(True, "cleared")
