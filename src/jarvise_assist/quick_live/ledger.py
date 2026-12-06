"""Quick resource ledger.

The only writer of ``assist_quick_ledger_entry``, ``assist_quick_ledger_watermark``,
and ``assist_quick_rate_state``. Exchange reads happen before ``BEGIN IMMEDIATE``.
Functions that run inside an open transaction do not start another one and do
not call the client.

Streak, group, and ``proposed_U`` formulas are PR-7. This module reserves the
caller's amounts and the caller's ``U``. The day check and the account check
run after this transaction has staged the snapshot and the funding rows, so
restored exposure and booked losses are in the totals. A refusal rolls that
staging back. Losses the snapshot does not book stay in the unbooked preview.
Gross loss sums the USDT losses and divides by the proposal's ``U`` once.
The account check compares Main risk, Quick headroom, open Quick risk, and
the proposal with ``account_risk_cap_u`` when that hidden setting is set,
and is skipped when it is unset. It runs after the snapshot is staged, so a
restored Quick fill is already in the Quick total and is not also priced as
Main. A reservation alone does not own the position under it.
``algo_slot`` rows use ``symbol=''`` (account-wide). Trade, snapshot, income,
and algo exposure source ids are the originating symbol plus the raw id, so
the same id on two symbols does not share a row. Snapshot ``amount`` is the
signed position quantity and is excluded from U sums.

``quick_ledger_shared_admission`` does not hook Main. A live admit fails closed
in both ``observe`` and ``enforced`` (reason ``live_admission_unavailable``)
before any read. Demo and paper are unchanged. 418 sets ``ban_until_ms``;
``dispatch_blocked`` is the gate. ``run_fenced_dispatch`` is not wrapped here.

Algo fit is observed Main algo orders, plus ``quick_main_headroom_algo``, plus
``quick_algo_headroom``, plus open Quick algo reservations and this proposal,
against ``quick_algo_cap``. A refused admit rolls the transaction back, so a
lease change and a reservation commit together or not at all.

Cooldown starts at ``quick_backoff_s`` and then multiplies the previous delay
(``cooldown_until_ms - updated_at_ms`` on that rate row) by
``quick_backoff_mult``, capped at ``quick_backoff_max_s``. When now is at
least ``quick_backoff_reset_s`` past the stored cooldown, the next delay
starts at ``quick_backoff_s`` again. The later of that delay and
``Retry-After`` wins. An existing later timer is not shortened. A 418 with no
``Retry-After`` bans for ``quick_ban_default_s`` and does not move
``updated_at_ms`` while a cooldown is stored, so the ladder stays readable.
A window record does not move ``updated_at_ms`` while a cooldown or ban is
stored. ``quick_ratelimit_refresh_min`` is minutes.
``rate_refresh_after_ms`` turns that into milliseconds and does not fetch
exchangeInfo.

``quick_ledger_retry_max`` is the total number of pre-read plus lock attempts.
``1`` means no retry. Snapshot age is the gap between the server-time sample taken before the
position read and a second sample taken after the open-order, algo, income,
and account position reads. ``updateTime`` is only the snapshot version stamp. ``release_remainder`` does not book fills: a
positive ``executed_qty`` is refused until those trade ids already have
realised rows. Reducing exposure (SETTLING) is not in this module.
``query_order`` looks up a regular order by its planned client id. Algo legs
are not looked up by client id in this PR. A client id matches only inside
the same namespace: a missing exchange id is the regular namespace, and an
``algo:`` id is the algo namespace. An empty exchange order id is missing.
Admission refuses ``symbol_not_exclusive`` when the symbol has an order or a
position change that Quick fills do not explain. The unexplained part of
another symbol's position counts as Main risk. A Main algo with ``reduceOnly``
false and ``closePosition`` not true adds its ``risk_u`` as well as a slot.
A fill with no ``risk_u`` reuses the open reservation, or the released
reservation amount. If neither exists the symbol is quarantined
(``exposure_quarantine``). ``applied`` stays put while an attempt on the
symbol has no exchange order id, and a booked fill whose exposure is missing
is transferred on a later pass.

Policy numbers live in the inert registry. The literals below are not thresholds:
``0`` empty sentinel, ``60`` seconds per minute, ``100`` percent base,
``1000`` milliseconds per second, ``418`` and ``429`` HTTP limit statuses,
``-1003`` Binance too-many-requests.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from jarvise_assist.quick_live.fence import TERMINAL_STATUSES, load_inert_overrides
from jarvise_assist.quick_live.repo import (
    Purpose,
    acquire_symbol_lease_in_tx,
    adopt_late_order,
    quick_symbol_busy_in_tx,
)
from jarvise_assist.quick_live.settings_inert import (
    inert_int,
    inert_text,
    parse_inert_decimal,
    parse_stored_inert,
)
from jarvise_ingest.db import transaction

# See the module docstring. Not policy thresholds.
_ALLOWED_LITERALS = frozenset({0, 60, 100, 1000, 418, 429, -1003})
_MS_PER_S = 1000
_MS_PER_MIN = 60
_PCT = 100
_HTTP_BAN = 418
_HTTP_TOO_MANY = 429
_CODE_TOO_MANY = -1003

_ACCOUNT_SYMBOL = ""
_ALGO_PREFIX = "algo:"
_NS_ORDER = "order"
_NS_ALGO = "algo"
_QUARANTINE_ID = "quarantine"
_STREAMS = ("positions", "open_orders", "algo_orders", "trades", "income")
_SYMBOL_RESOURCES = ("risk", "margin", "slot")
_RESOURCES = ("risk", "margin", "slot", "algo_slot")
_OPEN_KINDS = ("reservation", "exposure")
_USDT = "USDT"
_PEGGED = frozenset({"BNFCR", "USDC", "FDUSD", "BFUSD"})
_LEDGER_TX: ContextVar[bool] = ContextVar("quick_ledger_tx", default=False)

AlertHook = Callable[[str, dict[str, str]], None]


class LedgerIoError(RuntimeError):
    """A client read was attempted while a ledger transaction is open."""

    def __init__(self, method: str) -> None:
        self.method = method
        super().__init__(f"client call inside ledger transaction: {method}")


class _WatermarkConflict(Exception):
    """Stored watermarks moved between the pre-read and the write lock."""


class _Refused(Exception):
    """A ledger write is not ok. Raising rolls the open transaction back."""

    def __init__(self, result: LedgerResult) -> None:
        self.result = result
        super().__init__(result.reason)


class LedgerReader(Protocol):
    """Reads used before a ledger transaction. No signed writes.

    This is the ledger's reader contract. No adapter in this PR implements it
    against Binance. Callers inject a fake or a later adapter.

    - ``user_trades`` ``qty`` is signed (buy positive, sell negative). The
      exchange payload's quantity is unsigned; the adapter must sign it.
      ``from_id`` is inclusive. When ``from_id`` is omitted the adapter must
      still bound the read with a time window: the real futures ``userTrades``
      call requires one when ``fromId`` is absent. Rows are for ``symbol`` only.
      Optional ``clientOrderId`` is the Quick client id when the adapter has it.
    - ``query_order`` looks up one regular order by ``origClientOrderId`` (the
      planned client id stored on the attempt before send). It returns the
      order payload, including ``orderId``, or ``None`` when the exchange has
      no such order. Repair calls it before ``BEGIN IMMEDIATE`` for an attempt
      whose exchange order id was never stored. It must not run inside a
      ledger transaction. Algo legs are not looked up by client id in this PR
      (no ``clientAlgoId`` query; a repaired order is adopted with ``algo``
      false).
    - Open orders that are not Quick must carry ``risk_u`` (decimal string).
      A missing or unparsable ``risk_u`` refuses admission (``main_unpriced``).
      The same is required for a Main algo that opens exposure
      (``reduceOnly`` false and ``closePosition`` not true). A protective
      algo (``reduceOnly`` or ``closePosition`` true) is a slot only. An algo
      that carries neither flag stays a slot. An unreadable flag is
      ``main_unpriced``.
    - ``position_risk_u(symbol)`` is optional. The ledger reads it with
      ``getattr`` and does not require it on the protocol. It returns the
      Main position's risk in U for that symbol, or ``None`` when unknown.
      Unknown risk on a non-Quick position refuses admission.
    - ``server_time_ms`` is the exchange clock in milliseconds. Snapshot age
      uses two samples of it, not ``updateTime``.
    """

    def position_risk(self, *, symbol: str | None = None) -> list[Any]: ...

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]: ...

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False
    ) -> list[dict[str, Any]]: ...

    def user_trades(self, *, symbol: str, from_id: int | None = None) -> list[dict[str, Any]]: ...

    def query_order(self, *, symbol: str, orig_client_order_id: str) -> dict[str, Any] | None: ...

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]: ...

    def server_time_ms(self) -> int: ...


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


@dataclass(frozen=True)
class Proposal:
    """Caller-supplied bundle. Amounts are decimal strings. ``u`` is one unit of risk.

    ``risk_cap_u`` is the Quick day-check ceiling in U. This PR does not derive it.
    The account ceiling is the hidden setting ``account_risk_cap_u``, not a field here.
    """

    intent_id: str
    u: str
    risk_cap_u: str
    risk: str = "0"
    margin: str = "0"
    slot: str = "0"
    algo_slot: str = "0"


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
    """One ``userTrades`` id to move from reservation to exposure, plus its cash segment."""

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
    """One funding payment. Booked as its own realised row, never inside a trade."""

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
    risk_u: str | None
    asset_price: str | None
    client_id: str


@dataclass(frozen=True)
class _Bound:
    """One bound snapshot.

    ``server_ts`` is the exchange clock sampled immediately before the position
    read. ``version_ms`` is the position ``updateTime``, used only as the
    snapshot dedup id. A flat book has no ``updateTime``.
    """

    server_ts: int | None
    trade_s: int
    position_amt: Decimal
    trades: tuple[_Trade, ...]
    version_ms: int | None


@dataclass(frozen=True)
class _IncomeRow:
    tran_id: str
    amount: str
    time_ms: int
    symbol: str


@dataclass(frozen=True)
class _Pre:
    bound: _Bound
    server_ms: int
    orders: tuple[dict[str, Any], ...]
    algo_orders: tuple[dict[str, Any], ...]
    positions: tuple[Any, ...]
    incomes: tuple[_IncomeRow, ...]
    position_risk_u: dict[str, Decimal | None]
    other_trades: dict[str, tuple[_Trade, ...]]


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
    return LedgerSettings(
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
    )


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
    return resolved.ratelimit_refresh_min * _MS_PER_MIN * _MS_PER_S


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


def fee_signed(
    commission: Decimal,
    asset: str,
    asset_price: Decimal | None,
) -> tuple[Decimal, str | None]:
    """Copy of the ``_fee_usdt_and_other`` sign rule. Negative means a cost.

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


def _proposal_parts(
    proposal: Proposal,
) -> LedgerResult | tuple[dict[str, Decimal], Decimal]:
    if _decimal(proposal.u, signed=False) is None or Decimal(proposal.u) <= 0:
        return LedgerResult(False, "u")
    cap = _decimal(proposal.risk_cap_u, signed=False)
    if cap is None:
        return LedgerResult(False, "risk_cap")
    amounts: dict[str, Decimal] = {}
    raws = {
        "risk": proposal.risk,
        "margin": proposal.margin,
        "slot": proposal.slot,
        "algo_slot": proposal.algo_slot,
    }
    for resource, raw in raws.items():
        parsed = _decimal(raw, signed=False)
        if parsed is None:
            return LedgerResult(False, "amount")
        if parsed > 0:
            amounts[resource] = parsed
    if not amounts:
        return LedgerResult(False, "amount")
    return amounts, cap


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
    risk_u = raw.get("risk_u")
    if risk_u is not None and _decimal(str(risk_u), signed=False) is None:
        return None
    price = raw.get("asset_price")
    client = raw.get("clientOrderId")
    return _Trade(
        trade_id,
        order_id,
        qty,
        pnl,
        commission,
        asset,
        when,
        None if risk_u is None else str(risk_u),
        None if price is None else str(price),
        "" if client is None else str(client).strip(),
    )


def _parse_trades(rows: list[dict[str, Any]]) -> tuple[_Trade, ...] | None:
    parsed: list[_Trade] = []
    for raw in rows:
        trade = _parse_trade(raw)
        if trade is None:
            return None
        parsed.append(trade)
    parsed.sort(key=lambda item: item.trade_id)
    return tuple(parsed)


def _highest(trades: tuple[_Trade, ...]) -> int | None:
    if not trades:
        return None
    return max(trade.trade_id for trade in trades)


def _parse_incomes(rows: list[dict[str, Any]], symbol: str) -> tuple[_IncomeRow, ...] | LedgerResult:
    found: list[_IncomeRow] = []
    for raw in rows:
        kind = str(raw.get("incomeType") or "")
        if kind != "FUNDING_FEE":
            continue
        tran = str(raw.get("tranId") or "").strip()
        amount = raw.get("income")
        when = raw.get("time")
        row_symbol = str(raw.get("symbol") or symbol).upper()
        if tran == "" or type(amount) is not str or type(when) is not int:
            return LedgerResult(False, "income_incomplete")
        if _decimal(amount, signed=True) is None:
            return LedgerResult(False, "income_incomplete")
        found.append(_IncomeRow(tran, amount, when, row_symbol))
    return tuple(found)


def _bind(
    reader: LedgerReader,
    *,
    symbol: str,
    retries: int,
    last_known: int,
    generation_start_amt: Decimal,
    generation_start_trade_id: int,
) -> _Bound | LedgerResult:
    """Sandwich read. No snapshot is returned when the pair will not bind."""
    for _round in range(retries):
        _guard("user_trades")
        before_rows = reader.user_trades(symbol=symbol, from_id=None)
        before = _parse_trades(list(before_rows))
        if before is None:
            return LedgerResult(False, "trade")
        trade_before = _highest(before)
        if trade_before is None:
            trade_before = last_known
        _guard("server_time_ms")
        read_at = reader.server_time_ms()
        if type(read_at) is not int:
            raise TypeError("server_time_ms")
        _guard("position_risk")
        positions = reader.position_risk(symbol=symbol)
        _guard("user_trades")
        after_rows = reader.user_trades(symbol=symbol, from_id=trade_before)
        after = _parse_trades(list(after_rows))
        if after is None:
            return LedgerResult(False, "trade")
        trade_after = _highest(after)
        if trade_after is None:
            trade_after = trade_before
        if trade_after != trade_before:
            continue
        scoped = [row for row in positions if str(row.symbol).upper() == symbol]
        version_ms: int | None = None
        if not scoped:
            amt = Decimal("0")
        else:
            amt, version_ms = _position_view(scoped)
            if version_ms is None:
                return LedgerResult(False, "snapshot_time")
        total = Decimal("0")
        for trade in before:
            if generation_start_trade_id < trade.trade_id <= trade_before:
                total += trade.qty
        if total != amt - generation_start_amt:
            return LedgerResult(False, "position_mismatch")
        return _Bound(read_at, trade_before, amt, before, version_ms)
    return LedgerResult(False, "snapshot_unbound")


def _position_view(positions: list[Any]) -> tuple[Decimal, int | None]:
    if not positions:
        return Decimal("0"), None
    total = Decimal("0")
    newest: int | None = None
    for position in positions:
        total += Decimal(str(position.position_amt))
        stamp = position.update_time_ms
        if stamp is None:
            return total, None
        if type(stamp) is not int:
            return total, None
        if newest is None or stamp > newest:
            newest = stamp
    return total, newest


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


def _applied(marks: tuple[tuple[str, int | None, int | None, int | None], ...]) -> int:
    for stream, _server, _last, applied in marks:
        if stream == "trades" and applied is not None:
            return int(applied)
    return 0


def _positions_ts(marks: tuple[tuple[str, int | None, int | None, int | None], ...]) -> int | None:
    for stream, server, _last, _applied in marks:
        if stream == "positions":
            return None if server is None else int(server)
    return None


def _pread(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    settings: LedgerSettings,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    generation_start_amt: Decimal,
    generation_start_trade_id: int,
    marks: tuple[tuple[str, int | None, int | None, int | None], ...] | None = None,
) -> _Pre | LedgerResult:
    if marks is None:
        marks = _watermark_tuple(conn, venue, account_fp, symbol)
    bound = _bind(
        reader,
        symbol=symbol,
        retries=settings.snapshot_pair_retries,
        last_known=_last_known(marks),
        generation_start_amt=generation_start_amt,
        generation_start_trade_id=generation_start_trade_id,
    )
    if isinstance(bound, LedgerResult):
        return bound
    # Age covers the position read and the reads after it. updateTime is not the age.
    read_at = bound.server_ts
    _guard("open_orders")
    orders = tuple(reader.open_orders(symbol=None))
    _guard("open_algo_orders")
    algos = tuple(reader.open_algo_orders(symbol=None))
    _guard("income")
    income_rows = reader.income(symbol=symbol)
    incomes = _parse_incomes(list(income_rows), symbol)
    if isinstance(incomes, LedgerResult):
        return incomes
    _guard("position_risk")
    positions = tuple(reader.position_risk(symbol=None))
    other_trades: dict[str, tuple[_Trade, ...]] = {}
    seen_names: set[str] = set()
    for position in positions:
        name = str(position.symbol).upper()
        if name == "" or name == symbol or name in seen_names or _position_qty(position) == 0:
            continue
        seen_names.add(name)
        _guard("user_trades")
        other_rows = reader.user_trades(symbol=name, from_id=None)
        parsed = _parse_trades(list(other_rows))
        if parsed is None:
            return LedgerResult(False, "trade")
        other_trades[name] = parsed
    _guard("server_time_ms")
    end_ms = reader.server_time_ms()
    if type(end_ms) is not int:
        raise TypeError("server_time_ms")
    if read_at is None or end_ms - read_at > settings.snapshot_max_age_s * _MS_PER_S:
        return LedgerResult(False, "snapshot_age")
    return _Pre(
        bound,
        end_ms,
        orders,
        algos,
        positions,
        incomes,
        _risk_figures(reader, positions),
        other_trades,
    )


def _risk_figures(reader: LedgerReader, positions: tuple[Any, ...]) -> dict[str, Decimal | None]:
    """Price Main positions before the write lock. ``None`` means the figure is missing."""
    lookup = getattr(reader, "position_risk_u", None)
    figures: dict[str, Decimal | None] = {}
    for position in positions:
        name = str(position.symbol).upper()
        if name in figures:
            continue
        figures[name] = _figure(lookup, name)
    return figures


def _fee_blocks(
    conn: sqlite3.Connection,
    trades: tuple[_Trade, ...],
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    generation_start: int,
) -> bool:
    """Incomplete fee on a Quick trade above the generation start refuses entries.

    Main trades and ids at or below ``generation_start`` are not Quick's book.
    A trade that already has a realised row is skipped before the fee is priced.
    """
    order_ids, client_ids = _quick_ids(conn, venue, account_fp)
    for trade in trades:
        if trade.trade_id <= generation_start:
            continue
        if not _trade_is_quick(trade, symbol, order_ids, client_ids):
            continue
        if _has_entry(
            conn,
            venue,
            account_fp,
            symbol,
            "risk",
            "trade",
            _scoped_id(symbol, str(trade.trade_id)),
            "realised",
        ):
            continue
        amount, other = net_trade_amount(
            trade.realized_pnl,
            trade.commission,
            trade.asset,
            trade.asset_price,
        )
        if other is not None or amount is None:
            return True
    return False


def _namespace_of_id(order_id: str) -> str:
    if order_id.startswith(_ALGO_PREFIX):
        return _NS_ALGO
    return _NS_ORDER


def _stored_client_namespace(stored: object) -> str:
    """Namespace of a client id stored on an attempt.

    An ``algo:`` exchange id is the algo namespace. A regular id, or no id yet,
    is the order namespace. Algo legs are not matched by client id, so a fill
    that arrives before the exchange id is stored is a regular trade.
    """
    if stored is None:
        return _NS_ORDER
    text = str(stored).strip()
    if text == "":
        return _NS_ORDER
    return _namespace_of_id(text)


def _trade_namespace(trade: _Trade) -> str:
    return _namespace_of_id(trade.order_id.strip())


def _trade_is_quick(
    trade: _Trade,
    symbol: str,
    order_ids: set[tuple[str, str, str]],
    client_ids: set[tuple[str, str, str]],
) -> bool:
    """A trade is Quick when its order or client id is on an attempt for this symbol.

    The ``jv-`` prefix is not the discriminator. An ``adopt-`` attempt with a
    stored exchange order id is Quick. A Main order with the same id on another
    symbol is not. A client id matches only in the trade's namespace. A fill
    does not say which namespace an order id came from, so the order id matches
    the regular namespace or the algo namespace on this symbol.
    """
    if trade.client_id != "" and (symbol, _trade_namespace(trade), trade.client_id) in client_ids:
        return True
    token = trade.order_id.strip()
    if token == "":
        return False
    if token.startswith(_ALGO_PREFIX):
        plain = token[len(_ALGO_PREFIX) :]
        return plain != "" and (symbol, _NS_ALGO, plain) in order_ids
    return (symbol, _NS_ORDER, token) in order_ids or (symbol, _NS_ALGO, token) in order_ids


def _quick_ids(
    conn: sqlite3.Connection, venue: str, account_fp: str
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    """``(symbol, namespace, order id)`` and ``(symbol, namespace, client id)``.

    The namespace is ``order`` or ``algo``. A regular id does not own the algo
    id with the same digits, and neither owns that id on another symbol. A
    client id does not cross namespaces.
    """
    rows = conn.execute(
        """
        SELECT symbol, exchange_order_id, target_exchange_order_id, client_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    order_ids: set[tuple[str, str, str]] = set()
    client_ids: set[tuple[str, str, str]] = set()
    for row in rows:
        name = str(row["symbol"]).strip().upper()
        if name == "":
            continue
        for column in ("exchange_order_id", "target_exchange_order_id"):
            value = row[column]
            if value is None or str(value).strip() == "":
                continue
            text = str(value).strip()
            if text.startswith(_ALGO_PREFIX):
                plain = text[len(_ALGO_PREFIX) :]
                if plain != "":
                    order_ids.add((name, _NS_ALGO, plain))
            else:
                order_ids.add((name, _NS_ORDER, text))
        client = row["client_order_id"]
        if client is not None and str(client).strip() != "":
            client_ids.add((name, _stored_client_namespace(row["exchange_order_id"]), str(client).strip()))
    return order_ids, client_ids


def _order_token(order: Mapping[str, Any]) -> str:
    raw = order.get("orderId", order.get("algoId"))
    if raw is None:
        return ""
    return str(raw).strip()


def _client_token(order: Mapping[str, Any]) -> str:
    raw = order.get("clientOrderId", order.get("clientAlgoId"))
    if raw is None:
        return ""
    return str(raw).strip()


def _order_symbol(order: Mapping[str, Any]) -> str:
    raw = order.get("symbol")
    if type(raw) is not str:
        return ""
    return raw.strip().upper()


def _owned(
    order: Mapping[str, Any],
    order_ids: set[tuple[str, str, str]],
    client_ids: set[tuple[str, str, str]],
    *,
    algo: bool,
) -> bool:
    """True when this order is a Quick attempt on the same symbol and namespace.

    A missing symbol is not Quick. Regular orders do not match an algo id, and
    algo orders do not match a regular id. A client id matches only in this
    order's namespace.
    """
    symbol = _order_symbol(order)
    if symbol == "":
        return False
    namespace = _NS_ALGO if algo else _NS_ORDER
    client = _client_token(order)
    if client != "" and (symbol, namespace, client) in client_ids:
        return True
    token = _order_token(order)
    if token == "":
        return False
    if token.startswith(_ALGO_PREFIX):
        plain = token[len(_ALGO_PREFIX) :]
        return plain != "" and (symbol, _NS_ALGO, plain) in order_ids
    return (symbol, namespace, token) in order_ids


def _position_qty(position: Any) -> Decimal:
    return abs(Decimal(str(position.position_amt)))


def _abs(value: Decimal) -> Decimal:
    if value < 0:
        return -value
    return value


def _bool_flag(order: Mapping[str, Any], key: str) -> bool | None:
    """True or false when the flag is present and readable. None otherwise."""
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


def _algo_effect(order: Mapping[str, Any]) -> str:
    """``opening``, ``protective``, or ``ambiguous``.

    ``reduceOnly`` false with ``closePosition`` not true opens exposure.
    Either flag true is protective and counts as a slot only. An algo that
    carries neither flag stays a slot. A present flag that is not a boolean
    is ambiguous.
    """
    reduce_set = "reduceOnly" in order and order.get("reduceOnly") is not None
    close_set = "closePosition" in order and order.get("closePosition") is not None
    reduce_only = _bool_flag(order, "reduceOnly")
    close_pos = _bool_flag(order, "closePosition")
    if reduce_set and reduce_only is None:
        return "ambiguous"
    if close_set and close_pos is None:
        return "ambiguous"
    if reduce_only is True or close_pos is True:
        return "protective"
    if reduce_only is False and close_pos is not True:
        return "opening"
    return "protective"


def _quick_signed_qty(
    trades: tuple[_Trade, ...],
    symbol: str,
    order_ids: set[tuple[str, str, str]],
    client_ids: set[tuple[str, str, str]],
    generation_start: int,
) -> Decimal:
    """Signed sum of Quick fills with id above ``generation_start``."""
    total = Decimal("0")
    for trade in trades:
        if trade.trade_id <= generation_start:
            continue
        if not _trade_is_quick(trade, symbol, order_ids, client_ids):
            continue
        total += trade.qty
    return total


def _nonquick_share(
    position_amt: Decimal,
    quick_qty: Decimal,
    figure: Decimal | None,
) -> LedgerResult | Decimal:
    """Main risk for the position quantity Quick fills do not explain."""
    if position_amt == quick_qty:
        return Decimal("0")
    if figure is None:
        return LedgerResult(False, "main_unpriced")
    if position_amt == 0:
        return Decimal("0")
    gap = position_amt - quick_qty
    return figure * (_abs(gap) / _abs(position_amt))


def _symbol_exclusive(
    conn: sqlite3.Connection,
    pre: _Pre,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    generation_start_amt: Decimal,
    generation_start_trade_id: int,
) -> LedgerResult | None:
    """Refuse when this symbol has a position or order Quick does not own.

    The position change since generation start must equal the signed sum of
    Quick fills after that id. The caller's ``generation_start_amt`` is the
    position at the start, so a flat change admits. An order matches only on
    symbol, namespace, and id, and a client id only inside that namespace.
    """
    order_ids, client_ids = _quick_ids(conn, venue, account_fp)
    for order in pre.orders:
        if _order_symbol(order) != symbol:
            continue
        if not _owned(order, order_ids, client_ids, algo=False):
            return LedgerResult(False, "symbol_not_exclusive")
    for order in pre.algo_orders:
        if _order_symbol(order) != symbol:
            continue
        if not _owned(order, order_ids, client_ids, algo=True):
            return LedgerResult(False, "symbol_not_exclusive")
    quick = _quick_signed_qty(
        pre.bound.trades,
        symbol,
        order_ids,
        client_ids,
        generation_start_trade_id,
    )
    if quick != pre.bound.position_amt - generation_start_amt:
        return LedgerResult(False, "symbol_not_exclusive")
    return None


def _main_risk(
    conn: sqlite3.Connection,
    pre: _Pre,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
) -> LedgerResult | tuple[Decimal, Decimal]:
    """Return ``(main_risk_u, main_algo)`` or a refusal. Fail closed when unpriced.

    The admission symbol's position is not priced here: exclusivity already
    required Quick fills to explain its change. Another symbol contributes
    only the quantity those fills do not explain. An open reservation is not
    that proof. An opening Main algo adds ``risk_u`` and one slot. A
    protective algo adds the slot only.
    """
    order_ids, client_ids = _quick_ids(conn, venue, account_fp)
    main_risk = Decimal("0")
    for order in pre.orders:
        if _order_symbol(order) == symbol:
            continue
        if _owned(order, order_ids, client_ids, algo=False):
            continue
        if "risk_u" not in order:
            return LedgerResult(False, "main_unpriced")
        parsed = _decimal(str(order["risk_u"]), signed=False)
        if parsed is None:
            return LedgerResult(False, "main_unpriced")
        main_risk += parsed
    held: dict[str, Decimal] = {}
    for position in pre.positions:
        name = str(position.symbol).upper()
        if name == "" or name == symbol:
            continue
        held[name] = held.get(name, Decimal("0")) + Decimal(str(position.position_amt))
    for name, qty in held.items():
        if qty == 0:
            continue
        quick = _quick_signed_qty(
            pre.other_trades.get(name, ()),
            name,
            order_ids,
            client_ids,
            0,
        )
        share = _nonquick_share(qty, quick, pre.position_risk_u.get(name))
        if isinstance(share, LedgerResult):
            return share
        main_risk += share
    main_algo = Decimal("0")
    for order in pre.algo_orders:
        if _order_symbol(order) == symbol:
            continue
        if _owned(order, order_ids, client_ids, algo=True):
            continue
        effect = _algo_effect(order)
        if effect == "ambiguous":
            return LedgerResult(False, "main_unpriced")
        if effect == "opening":
            if "risk_u" not in order:
                return LedgerResult(False, "main_unpriced")
            parsed = _decimal(str(order["risk_u"]), signed=False)
            if parsed is None:
                return LedgerResult(False, "main_unpriced")
            main_risk += parsed
        main_algo += Decimal("1")
    return main_risk, main_algo


def _figure(risk_lookup: object, symbol: str) -> Decimal | None:
    if not callable(risk_lookup):
        return None
    raw = risk_lookup(symbol)
    if raw is None:
        return None
    return _decimal(str(raw), signed=False)


def _gross_loss_u(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    unit: Decimal,
    extra_usdt: Decimal,
) -> Decimal:
    """Realised losses in U. Profits do not reduce the sum. Day windows are PR-7.

    USDT losses are added first, including ``extra_usdt`` from rows this
    transaction has not written yet, and that total is divided by ``unit`` once.
    """
    rows = conn.execute(
        """
        SELECT amount FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND resource='risk'
          AND entry_kind='realised' AND state='consumed'
          AND source IN ('trade', 'income')
        """,
        (venue, account_fp),
    ).fetchall()
    total = extra_usdt
    for row in rows:
        amount = Decimal(str(row["amount"]))
        if amount < 0:
            total -= amount
    return total / unit


def _sum_open(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    resource: str,
) -> Decimal:
    rows = conn.execute(
        """
        SELECT amount FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND resource=?
          AND entry_kind IN ('reservation', 'exposure')
          AND state='open'
          AND source IN ('intent', 'trade')
        """,
        (venue, account_fp, resource),
    ).fetchall()
    total = Decimal("0")
    for row in rows:
        total += Decimal(str(row["amount"]))
    return total


def _symbol_reserved(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    now_ms: int,
    intent_id: str,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=?
          AND entry_kind='reservation' AND state='open'
          AND resource IN ('risk', 'margin', 'slot')
          AND source='intent' AND source_id != ?
        LIMIT 1
        """,
        (venue, account_fp, symbol, intent_id),
    ).fetchone()
    if row is not None:
        return True
    if not _holder_has_symbol(conn, venue, account_fp, symbol, holder, now_ms):
        return False
    if _intent_has_open(conn, venue, account_fp, intent_id):
        return False
    other = conn.execute(
        """
        SELECT 1 FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=?
          AND entry_kind='reservation' AND state='open'
          AND source='intent' AND source_id != ?
        LIMIT 1
        """,
        (venue, account_fp, symbol, intent_id),
    ).fetchone()
    return other is not None


def _holder_has_symbol(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    now_ms: int,
) -> bool:
    row = conn.execute(
        """
        SELECT holder_id, expires_at_ms FROM assist_quick_lease
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    if row is None or row["holder_id"] is None or row["expires_at_ms"] is None:
        return False
    return str(row["holder_id"]) == holder and int(row["expires_at_ms"]) > now_ms


def _intent_has_open(conn: sqlite3.Connection, venue: str, account_fp: str, intent_id: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND source='intent' AND source_id=?
          AND entry_kind='reservation' AND state='open'
        LIMIT 1
        """,
        (venue, account_fp, intent_id),
    ).fetchone()
    return row is not None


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


def _rate_row(
    conn: sqlite3.Connection,
    venue: str,
    window: RateWindow,
) -> sqlite3.Row | None:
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
        # Keep the limit-event stamp so the next cooldown can read the last delay.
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


def _has_entry(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    resource: str,
    source: str,
    source_id: str,
    entry_kind: str,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=? AND resource=?
          AND source=? AND source_id=? AND entry_kind=?
        LIMIT 1
        """,
        (venue, account_fp, symbol, resource, source, source_id, entry_kind),
    ).fetchone()
    return row is not None


def _insert_entry(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    resource: str,
    source: str,
    source_id: str,
    entry_kind: str,
    amount: str,
    state: str,
    event_ts: int | None,
    now_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_ledger_entry (
            venue, account_fp, symbol, resource, source, source_id, entry_kind,
            amount, state, exchange_event_ts_ms, created_at_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            venue,
            account_fp,
            symbol,
            resource,
            source,
            source_id,
            entry_kind,
            amount,
            state,
            event_ts,
            now_ms,
            now_ms,
        ),
    )


def _upsert_watermark(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    stream: str,
    server_ts: int | None,
    last_trade_id: int | None,
    applied_trade_id: int | None,
    now_ms: int,
) -> None:
    current = conn.execute(
        """
        SELECT server_ts, last_trade_id, applied_trade_id
        FROM assist_quick_ledger_watermark
        WHERE venue=? AND account_fp=? AND symbol=? AND stream=?
        """,
        (venue, account_fp, symbol, stream),
    ).fetchone()
    if current is not None and current["applied_trade_id"] is not None:
        stored = int(current["applied_trade_id"])
        if applied_trade_id is None or stored > applied_trade_id:
            applied_trade_id = stored
    if (
        current is not None
        and current["server_ts"] is not None
        and server_ts is not None
        and int(current["server_ts"]) > server_ts
    ):
        return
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
        (
            venue,
            account_fp,
            symbol,
            stream,
            server_ts,
            last_trade_id,
            applied_trade_id,
            now_ms,
        ),
    )


def _resource_symbol(resource: str, symbol: str) -> str:
    if resource == "algo_slot":
        return _ACCOUNT_SYMBOL
    return symbol


def _scoped_id(symbol: str, raw_id: str) -> str:
    """Dedupe id for one symbol. The raw id alone collides across symbols.

    Used for trade exposure, realised cash, snapshot exposure, and income.
    ``algo_slot`` still stores ``symbol=''``; the symbol stays in this id.
    """
    return f"{symbol}:{raw_id}"


def _trade_id_from_scoped(symbol: str, source_id: str) -> int | None:
    prefix = f"{symbol}:"
    if not source_id.startswith(prefix):
        return None
    text = source_id[len(prefix) :]
    if text == "0" or (text.isascii() and text.isdigit() and text[0] != "0"):
        return int(text)
    return None


def _insert_reservations(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    amounts: Mapping[str, Decimal],
    now_ms: int,
) -> None:
    for resource, amount in amounts.items():
        stored_symbol = _resource_symbol(resource, symbol)
        _insert_entry(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=stored_symbol,
            resource=resource,
            source="intent",
            source_id=intent_id,
            entry_kind="reservation",
            amount=_text_amount(amount),
            state="open",
            event_ts=None,
            now_ms=now_ms,
        )


def _booked_trade_ids(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> set[int]:
    rows = conn.execute(
        """
        SELECT source_id FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=?
          AND resource='risk' AND source='trade' AND entry_kind='realised'
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    found: set[int] = set()
    for row in rows:
        trade_id = _trade_id_from_scoped(symbol, str(row["source_id"]))
        if trade_id is not None:
            found.add(trade_id)
    return found


def _prefix_applied(current: int, quick_ids: tuple[int, ...], booked: set[int]) -> int:
    """Highest Quick id at or below which every known Quick id is booked.

    Ids that are not in ``quick_ids`` are not holes. An unbooked Quick id stops
    the prefix so a later id cannot hide it.
    """
    cursor = current
    for trade_id in sorted(set(quick_ids)):
        if trade_id <= cursor:
            continue
        if trade_id not in booked:
            break
        cursor = trade_id
    return cursor


def _insert_realised(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    trade_id: int,
    amount: str,
    event_ts: int,
    now_ms: int,
) -> None:
    _insert_entry(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        resource="risk",
        source="trade",
        source_id=_scoped_id(symbol, str(trade_id)),
        entry_kind="realised",
        amount=amount,
        state="consumed",
        event_ts=event_ts,
        now_ms=now_ms,
    )


def _settle_trade(
    conn: sqlite3.Connection,
    trade: _Trade,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    applied: int,
    generation_start: int,
    trade_ceiling: int | None,
    order_ids: set[tuple[str, str, str]],
    client_ids: set[tuple[str, str, str]],
    alert: AlertHook | None,
    op: str,
) -> tuple[bool, LedgerResult | None]:
    """Book one Quick trade. ``(True, None)`` when the trade is Quick.

    A trade at or below ``applied`` is still settled when its cash or its
    exposure is missing. ``risk_u`` wins when it is present. Otherwise the
    open or released reservation supplies the exposure. No planned amount
    quarantines the symbol. A fee that cannot be priced returns
    ``fee_incomplete`` and writes nothing further for this trade.
    """
    if trade.trade_id <= generation_start:
        return False, None
    if trade_ceiling is not None and trade.trade_id > trade_ceiling:
        return False, None
    if not _trade_is_quick(trade, symbol, order_ids, client_ids):
        return False, None
    source_id = _scoped_id(symbol, str(trade.trade_id))
    cash_booked = _has_entry(conn, venue, account_fp, symbol, "risk", "trade", source_id, "realised")
    intent = _intent_for_order(conn, venue, account_fp, symbol, trade.order_id, trade.client_id)
    portions = _portions_for_trade(conn, venue, account_fp, symbol, intent, trade.risk_u)
    missing = _exposure_missing(conn, venue, account_fp, symbol, source_id, portions)
    if trade.trade_id <= applied and cash_booked and not missing and _has_positive_portion(portions):
        return True, None
    amount: str | None = None
    if not cash_booked:
        amount, other = net_trade_amount(
            trade.realized_pnl,
            trade.commission,
            trade.asset,
            trade.asset_price,
        )
        if other is not None or amount is None:
            return True, LedgerResult(False, "fee_incomplete")
    quarantined = False
    exposed = _has_entry(conn, venue, account_fp, symbol, "risk", "trade", source_id, "exposure")
    if intent is not None and trade.risk_u is None and not _has_positive_portion(portions) and not exposed:
        _mark_quarantine(conn, venue=venue, account_fp=account_fp, symbol=symbol, now_ms=now_ms)
        _alert(alert, "exposure_quarantine", op, "no_planned_amount")
        quarantined = True
    if missing:
        mismatch = _move_reservation_to_exposure(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            intent_id=intent,
            source_id=source_id,
            portions=portions,
            fee_part=Decimal("0"),
            terminal=False,
            now_ms=now_ms,
        )
        if mismatch is not None:
            _alert(alert, "book_mismatch", op, mismatch)
    elif (
        not quarantined
        and intent is not None
        and trade.risk_u is None
        and not cash_booked
        and _released_open(conn, venue, account_fp, symbol, intent)
    ):
        _alert(alert, "book_mismatch", op, "released")
    if amount is not None:
        _insert_realised(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            trade_id=trade.trade_id,
            amount=amount,
            event_ts=trade.time_ms,
            now_ms=now_ms,
        )
    return True, None


def _book_prefix_realised(
    conn: sqlite3.Connection,
    pre: _Pre,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    applied: int,
    generation_start: int,
    alert: AlertHook | None = None,
) -> LedgerResult | int:
    """Book cash and exposure for Quick trades at or below ``trade_S``.

    A fill at or below ``applied`` is revisited when its exposure was never
    transferred. ``risk_u`` sets the risk portion when it is present. The
    reservation supplies it otherwise, including a released planned amount.
    Returns the contiguous booked Quick prefix, held back while an attempt
    still has no exchange order id, or ``fee_incomplete``.
    """
    order_ids, client_ids = _quick_ids(conn, venue, account_fp)
    quick: list[_Trade] = []
    for trade in pre.bound.trades:
        counted, failed = _settle_trade(
            conn,
            trade,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            now_ms=now_ms,
            applied=applied,
            generation_start=generation_start,
            trade_ceiling=pre.bound.trade_s,
            order_ids=order_ids,
            client_ids=client_ids,
            alert=alert,
            op="snapshot",
        )
        if failed is not None:
            return failed
        if counted:
            quick.append(trade)
    if _attempt_missing_exchange_id(conn, venue, account_fp, symbol):
        return applied
    booked = _booked_trade_ids(conn, venue, account_fp, symbol)
    return _prefix_applied(applied, tuple(trade.trade_id for trade in quick), booked)


def _apply_snapshot(
    conn: sqlite3.Connection,
    pre: _Pre,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    marks: tuple[tuple[str, int | None, int | None, int | None], ...],
    generation_start: int,
    alert: AlertHook | None = None,
) -> LedgerResult | None:
    """Store a bound snapshot when its read is not older than the stored watermark.

    ``server_ts`` is the read clock. The dedup id is ``updateTime`` when the
    book is held, and the read clock when it is flat. Quick trades above
    ``applied`` and at or below ``trade_S`` get a realised cash row and one
    exposure transfer before ``applied`` moves. ``amount`` on the snapshot row
    is signed quantity, not U.
    """
    stamp = pre.bound.server_ts
    if stamp is None:
        return None
    stored_ts = _positions_ts(marks)
    if stored_ts is not None and stamp < stored_ts:
        _upsert_watermark(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            stream="open_orders",
            server_ts=pre.server_ms,
            last_trade_id=None,
            applied_trade_id=None,
            now_ms=now_ms,
        )
        _upsert_watermark(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            stream="algo_orders",
            server_ts=pre.server_ms,
            last_trade_id=None,
            applied_trade_id=None,
            now_ms=now_ms,
        )
        return None
    applied = _book_prefix_realised(
        conn,
        pre,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        now_ms=now_ms,
        applied=_applied(marks),
        generation_start=generation_start,
        alert=alert,
    )
    if isinstance(applied, LedgerResult):
        return applied
    raw_stamp = str(pre.bound.version_ms if pre.bound.version_ms is not None else stamp)
    source_id = _scoped_id(symbol, raw_stamp)
    if not _has_entry(
        conn,
        venue,
        account_fp,
        symbol,
        "risk",
        "snapshot",
        source_id,
        "exposure",
    ):
        _insert_entry(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            resource="risk",
            source="snapshot",
            source_id=source_id,
            entry_kind="exposure",
            amount=_text_amount(pre.bound.position_amt),
            state="open",
            event_ts=None,
            now_ms=now_ms,
        )
    _upsert_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="positions",
        server_ts=stamp,
        last_trade_id=pre.bound.trade_s,
        applied_trade_id=applied,
        now_ms=now_ms,
    )
    _upsert_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="trades",
        server_ts=stamp,
        last_trade_id=pre.bound.trade_s,
        applied_trade_id=applied,
        now_ms=now_ms,
    )
    _upsert_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="open_orders",
        server_ts=pre.server_ms,
        last_trade_id=None,
        applied_trade_id=None,
        now_ms=now_ms,
    )
    _upsert_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="algo_orders",
        server_ts=pre.server_ms,
        last_trade_id=None,
        applied_trade_id=None,
        now_ms=now_ms,
    )
    return None


def _book_incomes(
    conn: sqlite3.Connection,
    incomes: tuple[_IncomeRow, ...],
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> None:
    for income in incomes:
        source_id = _scoped_id(income.symbol, income.tran_id)
        if _has_entry(
            conn,
            venue,
            account_fp,
            income.symbol,
            "risk",
            "income",
            source_id,
            "realised",
        ):
            continue
        _insert_entry(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=income.symbol,
            resource="risk",
            source="income",
            source_id=source_id,
            entry_kind="realised",
            amount=_text_amount(Decimal(income.amount)),
            state="consumed",
            event_ts=income.time_ms,
            now_ms=now_ms,
        )


def _unbooked_loss_usdt(
    conn: sqlite3.Connection,
    pre: _Pre,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    applied: int,
    generation_start: int,
) -> Decimal:
    """USDT losses ``_book_prefix_realised`` and ``_book_incomes`` would insert.

    Quick trades above ``applied`` and the generation start, at or below
    ``trade_S``, owned by an attempt row, plus funding rows in this pre-read
    that do not already have a realised row. Profits are not subtracted.
    Writes nothing.
    """
    total = Decimal("0")
    order_ids, client_ids = _quick_ids(conn, venue, account_fp)
    for trade in pre.bound.trades:
        if trade.trade_id <= applied or trade.trade_id <= generation_start:
            continue
        if trade.trade_id > pre.bound.trade_s:
            continue
        if not _trade_is_quick(trade, symbol, order_ids, client_ids):
            continue
        if _has_entry(
            conn,
            venue,
            account_fp,
            symbol,
            "risk",
            "trade",
            _scoped_id(symbol, str(trade.trade_id)),
            "realised",
        ):
            continue
        amount, other = net_trade_amount(
            trade.realized_pnl,
            trade.commission,
            trade.asset,
            trade.asset_price,
        )
        if other is not None or amount is None:
            continue
        value = Decimal(amount)
        if value < 0:
            total -= value
    for income in pre.incomes:
        if _has_entry(
            conn,
            venue,
            account_fp,
            income.symbol,
            "risk",
            "income",
            _scoped_id(income.symbol, income.tran_id),
            "realised",
        ):
            continue
        value = Decimal(income.amount)
        if value < 0:
            total -= value
    return total


def _intent_for_order(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    order_id: str,
    client_id: str = "",
) -> str | None:
    """Intent for this fill. Client id matches only in the fill's namespace.

    A regular fill does not take an algo attempt's client id. An attempt whose
    exchange id is not stored yet is the regular namespace, so a client-id-only
    fill still finds it.
    """
    token = order_id.strip()
    namespace = _namespace_of_id(token) if token != "" else _NS_ORDER
    if token != "":
        if token.startswith(_ALGO_PREFIX):
            plain = token[len(_ALGO_PREFIX) :]
            algo = token
        else:
            plain = token
            algo = f"{_ALGO_PREFIX}{token}"
        row = conn.execute(
            """
            SELECT intent_id FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND symbol=?
              AND (
                exchange_order_id IN (?, ?)
                OR target_exchange_order_id IN (?, ?)
              )
            ORDER BY created_at_ms DESC
            LIMIT 1
            """,
            (venue, account_fp, symbol, plain, algo, plain, algo),
        ).fetchone()
        if row is not None:
            return str(row["intent_id"])
    client = client_id.strip()
    if client == "":
        return None
    matched = conn.execute(
        """
        SELECT intent_id, exchange_order_id FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND client_order_id=?
        ORDER BY created_at_ms DESC
        LIMIT 1
        """,
        (venue, account_fp, symbol, client),
    ).fetchone()
    if matched is None:
        return None
    if _stored_client_namespace(matched["exchange_order_id"]) != namespace:
        return None
    return str(matched["intent_id"])


def _symbol_quarantined(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> bool:
    return _has_entry(
        conn,
        venue,
        account_fp,
        symbol,
        "risk",
        "intent",
        _QUARANTINE_ID,
        "exposure",
    )


def _mark_quarantine(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
) -> None:
    """Remember that this symbol's exposure could not be reconstructed."""
    if _symbol_quarantined(conn, venue, account_fp, symbol):
        return
    _insert_entry(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        resource="risk",
        source="intent",
        source_id=_QUARANTINE_ID,
        entry_kind="exposure",
        amount="0",
        state="open",
        event_ts=None,
        now_ms=now_ms,
    )


def _attempt_missing_exchange_id(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> bool:
    """True when a fill might still belong to an attempt with no exchange id.

    Rejected, aborted, and unused planned rows cannot gain a fill. ``applied``
    must not move past trades while one of these rows is open, or a later
    attach would find the fill already behind the watermark.
    """
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
          AND state != 'ABORTED'
          AND (terminal_outcome IS NULL OR terminal_outcome != 'REJECTED')
          AND NOT (state = 'PLANNED' AND planned_used = 0)
        LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    return row is not None


def _open_reservation(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    resource: str,
    intent_id: str,
) -> sqlite3.Row | None:
    stored = _resource_symbol(resource, symbol)
    return conn.execute(
        """
        SELECT amount, state FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=? AND resource=?
          AND source='intent' AND source_id=? AND entry_kind='reservation'
          AND state='open'
        """,
        (venue, account_fp, stored, resource, intent_id),
    ).fetchone()


def _set_reservation(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    resource: str,
    intent_id: str,
    amount: Decimal,
    state: str,
    now_ms: int,
) -> None:
    stored = _resource_symbol(resource, symbol)
    conn.execute(
        """
        UPDATE assist_quick_ledger_entry
        SET amount=?, state=?, updated_at_ms=?
        WHERE venue=? AND account_fp=? AND symbol=? AND resource=?
          AND source='intent' AND source_id=? AND entry_kind='reservation'
          AND state='open'
        """,
        (
            _text_amount(amount),
            state,
            now_ms,
            venue,
            account_fp,
            stored,
            resource,
            intent_id,
        ),
    )


def _released_open(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
) -> bool:
    """True when a reservation exists and is not open. Those are not resurrected."""
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND source='intent' AND source_id=?
          AND entry_kind='reservation' AND state='released'
          AND (symbol=? OR symbol='')
        LIMIT 1
        """,
        (venue, account_fp, intent_id, symbol),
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
    generation_start_amt: str = "0",
    generation_start_trade_id: int = 0,
    rate_windows: tuple[RateWindow, ...] = (),
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
    on_before_lock: Callable[[int], None] | None = None,
    on_locked: Callable[[], None] | None = None,
) -> LedgerResult:
    """Reserve one Quick intent. Lease confirm and the reservation share one transaction.

    Exchange reads run before ``BEGIN IMMEDIATE``. ``quick_ledger_retry_max`` is
    the total number of attempts. ``1`` does not retry. A watermark change rolls
    back and the loop tries again until that count is spent, then refuses.
    Venue ``live`` is refused before any read.
    ``on_before_lock`` runs after the pre-read and before the write lock.
    ``on_locked`` runs inside the lock after the reservation is staged.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    holder_s = _text(holder, "holder")
    intent_s = _text(proposal.intent_id, "intent_id")
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    start_amt = _decimal(generation_start_amt, signed=True)
    if start_amt is None:
        return LedgerResult(False, "amount")
    if type(generation_start_trade_id) is not int or generation_start_trade_id < 0:
        raise ValueError("generation_start_trade_id")
    parts = _proposal_parts(proposal)
    if isinstance(parts, LedgerResult):
        return parts
    amounts, risk_cap = parts
    unit = Decimal(proposal.u)
    if venue_s == "live":
        return LedgerResult(False, "live_admission_unavailable")
    for window in rate_windows:
        _check_window(window)
    for index in range(resolved.retry_max):
        seen = _watermark_tuple(conn, venue_s, account_s, symbol_s)
        pre = _pread(
            conn,
            reader,
            resolved,
            venue=venue_s,
            account_fp=account_s,
            symbol=symbol_s,
            generation_start_amt=start_amt,
            generation_start_trade_id=generation_start_trade_id,
            marks=seen,
        )
        if isinstance(pre, LedgerResult):
            return pre
        if on_before_lock is not None:
            on_before_lock(index)
        try:
            with _ledger_tx(conn, resolved):
                current = _watermark_tuple(conn, venue_s, account_s, symbol_s)
                if current != seen:
                    raise _WatermarkConflict()
                result = _admit_locked(
                    conn,
                    pre,
                    resolved,
                    venue=venue_s,
                    account_fp=account_s,
                    symbol=symbol_s,
                    holder=holder_s,
                    intent_id=intent_s,
                    amounts=amounts,
                    risk_cap=risk_cap,
                    unit=unit,
                    now_wall_ms=wall,
                    now_mono_ms=mono,
                    purpose=purpose,
                    rate_windows=rate_windows,
                    generation_start_trade_id=generation_start_trade_id,
                    generation_start_amt=start_amt,
                    on_locked=on_locked,
                    alert=alert,
                )
                if not result.ok:
                    raise _Refused(result)
            return result
        except _WatermarkConflict:
            continue
        except _Refused as refused:
            return refused.result
        except LedgerIoError:
            _rollback_quietly(conn)
            _alert(alert, "reader_io", "admit")
            return LedgerResult(False, "reader_io")
        except sqlite3.Error:
            _rollback_quietly(conn)
            _alert(alert, "db", "admit")
            return LedgerResult(False, "db_failed")
    return LedgerResult(False, "watermark")


def _admit_locked(
    conn: sqlite3.Connection,
    pre: _Pre,
    settings: LedgerSettings,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    intent_id: str,
    amounts: Mapping[str, Decimal],
    risk_cap: Decimal,
    unit: Decimal,
    now_wall_ms: int,
    now_mono_ms: int,
    purpose: Purpose,
    rate_windows: tuple[RateWindow, ...],
    generation_start_trade_id: int,
    generation_start_amt: Decimal,
    on_locked: Callable[[], None] | None,
    alert: AlertHook | None,
) -> LedgerResult:
    if _intent_has_open(conn, venue, account_fp, intent_id):
        return LedgerResult(False, "duplicate")
    marks = _watermark_tuple(conn, venue, account_fp, symbol)
    if _fee_blocks(
        conn,
        pre.bound.trades,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        generation_start=generation_start_trade_id,
    ):
        return LedgerResult(False, "fee_incomplete")
    blocked = rate_block_reason(conn, venue, now_wall_ms)
    if blocked is not None:
        return LedgerResult(False, blocked)
    budget = _budget_block(conn, venue, rate_windows, settings, now_wall_ms)
    if budget is not None:
        return LedgerResult(False, budget)
    if _symbol_quarantined(conn, venue, account_fp, symbol):
        return LedgerResult(False, "exposure_quarantine")
    exclusive = _symbol_exclusive(
        conn,
        pre,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        generation_start_amt=generation_start_amt,
        generation_start_trade_id=generation_start_trade_id,
    )
    if exclusive is not None:
        return exclusive
    # Stage the book this pre-read would restore, then judge the caps against
    # that state. Main risk is priced after the stage so a restored Quick fill
    # is already in the Quick total. A later refusal rolls the stage back.
    # No client read runs here.
    snap = _apply_snapshot(
        conn,
        pre,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        now_ms=now_wall_ms,
        marks=marks,
        generation_start=generation_start_trade_id,
        alert=alert,
    )
    if isinstance(snap, LedgerResult):
        return snap
    _book_incomes(conn, pre.incomes, venue=venue, account_fp=account_fp, now_ms=now_wall_ms)
    if pre.incomes:
        _upsert_watermark(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            stream="income",
            server_ts=pre.server_ms,
            last_trade_id=None,
            applied_trade_id=None,
            now_ms=now_wall_ms,
        )
    if _symbol_quarantined(conn, venue, account_fp, symbol):
        return LedgerResult(False, "exposure_quarantine")
    observed = _main_risk(
        conn,
        pre,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
    )
    if isinstance(observed, LedgerResult):
        return observed
    main_risk, main_algo = observed
    quick_risk = _sum_open(conn, venue, account_fp, "risk")
    proposed_risk = amounts.get("risk", Decimal("0"))
    # Day check is Quick only. Main risk and the headroom are not in it.
    # Pending USDT is what the snapshot left unbooked (a stale read). Booked
    # losses are already in the gross-loss rows.
    pending_usdt = _unbooked_loss_usdt(
        conn,
        pre,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        applied=_applied(marks),
        generation_start=generation_start_trade_id,
    )
    day_used = _gross_loss_u(conn, venue, account_fp, unit, pending_usdt) + quick_risk + proposed_risk
    if day_used > risk_cap:
        return LedgerResult(False, "day_cap")
    account_cap = settings.account_risk_cap_u
    if account_cap is not None:
        account_used = main_risk + Decimal(settings.main_headroom_risk_u) + quick_risk + proposed_risk
        if account_used > account_cap:
            return LedgerResult(False, "account_cap")
    quick_algo = _sum_open(conn, venue, account_fp, "algo_slot")
    proposed_algo = amounts.get("algo_slot", Decimal("0"))
    # Main's reserved slots and the exchange-cap cushion are separate settings.
    algo_used = (
        main_algo
        + Decimal(settings.main_headroom_algo)
        + Decimal(settings.algo_headroom)
        + quick_algo
        + proposed_algo
    )
    if algo_used > Decimal(settings.algo_cap):
        return LedgerResult(False, "algo_cap")
    if quick_symbol_busy_in_tx(conn, venue, account_fp, symbol):
        lease = acquire_symbol_lease_in_tx(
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
        reason = lease.reason if not lease.ok else "busy"
        return LedgerResult(False, reason, lease.epoch)
    if _symbol_reserved(conn, venue, account_fp, symbol, holder, now_wall_ms, intent_id):
        return LedgerResult(False, "symbol_reserved")
    lease = acquire_symbol_lease_in_tx(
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
    if not lease.ok:
        return LedgerResult(False, lease.reason, lease.epoch)
    _insert_reservations(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        intent_id=intent_id,
        amounts=amounts,
        now_ms=now_wall_ms,
    )
    _record_windows(conn, venue, rate_windows, now_wall_ms, add_cost=True)
    if on_locked is not None:
        on_locked()
    return LedgerResult(True, "admitted", lease.epoch)


def _planned_reservation_amount(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    resource: str,
    intent_id: str,
) -> Decimal | None:
    """Positive open amount, or the released amount when that is all that remains."""
    stored = _resource_symbol(resource, symbol)
    rows = conn.execute(
        """
        SELECT amount, state FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND symbol=? AND resource=?
          AND source='intent' AND source_id=? AND entry_kind='reservation'
          AND state IN ('open', 'released')
        """,
        (venue, account_fp, stored, resource, intent_id),
    ).fetchall()
    open_amount: Decimal | None = None
    released_amount: Decimal | None = None
    for row in rows:
        amount = Decimal(str(row["amount"]))
        if amount <= 0:
            continue
        if str(row["state"]) == "open":
            open_amount = amount
        elif str(row["state"]) == "released":
            released_amount = amount
    if open_amount is not None:
        return open_amount
    return released_amount


def _portions_for_trade(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str | None,
    risk_u: str | None,
) -> dict[str, Decimal]:
    """One rule for every resource, whether or not ``risk_u`` is present.

    Margin, slot, and algo_slot come from the intent's reservation. Risk does
    too when ``risk_u`` is absent. A positive open amount wins. Otherwise the
    released amount is the planned figure, so a late fill can restore exposure.
    A positive ``risk_u`` replaces only the risk amount. Zero ``risk_u`` adds
    no risk exposure.
    """
    found: dict[str, Decimal] = {}
    if intent_id is not None:
        for resource in _RESOURCES:
            amount = _planned_reservation_amount(conn, venue, account_fp, symbol, resource, intent_id)
            if amount is None or amount <= 0:
                continue
            found[resource] = amount
    if risk_u is None:
        return found
    amount = Decimal(risk_u)
    if amount > 0:
        found["risk"] = amount
    else:
        found.pop("risk", None)
    return found


def _has_positive_portion(portions: Mapping[str, Decimal]) -> bool:
    for amount in portions.values():
        if amount > 0:
            return True
    return False


def _exposure_missing(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    source_id: str,
    portions: Mapping[str, Decimal],
) -> bool:
    for resource, portion in portions.items():
        if portion <= 0:
            continue
        if not _has_entry(
            conn,
            venue,
            account_fp,
            _resource_symbol(resource, symbol),
            resource,
            "trade",
            source_id,
            "exposure",
        ):
            return True
    return False


def _move_reservation_to_exposure(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str | None,
    source_id: str,
    portions: Mapping[str, Decimal],
    fee_part: Decimal,
    terminal: bool,
    now_ms: int,
) -> str | None:
    """Transfer one fill. Deduped on the exposure row. Does not insert cash.

    A released or missing reservation still inserts exposure and returns that
    reason. An over-consume clamps the reservation and returns ``over_consume``.
    Nothing is raised, and a released row is not reopened.
    """
    released = False
    if intent_id is not None:
        released = _released_open(conn, venue, account_fp, symbol, intent_id)
    mismatch: str | None = "released" if released else None
    planned: list[tuple[str, Decimal, str]] = []
    for resource, portion in portions.items():
        stored = _resource_symbol(resource, symbol)
        if portion > 0 and _has_entry(
            conn, venue, account_fp, stored, resource, "trade", source_id, "exposure"
        ):
            continue
        consume = portion + fee_part if resource == "risk" else portion
        if consume == 0 and not terminal:
            continue
        if released or intent_id is None:
            if consume > 0 and intent_id is None:
                mismatch = mismatch or "no_reservation"
            continue
        row = _open_reservation(conn, venue, account_fp, symbol, resource, intent_id)
        if row is None:
            if consume > 0:
                mismatch = mismatch or "no_reservation"
            continue
        remaining = Decimal(str(row["amount"])) - consume
        if remaining < 0:
            mismatch = "over_consume"
            remaining = Decimal("0")
        if remaining == 0:
            state = "consumed"
        elif terminal:
            state = "released"
        else:
            state = "open"
        planned.append((resource, remaining, state))
    for resource, remaining, state in planned:
        _set_reservation(
            conn,
            venue,
            account_fp,
            symbol,
            resource,
            intent_id or "",
            remaining,
            state,
            now_ms,
        )
    for resource, portion in portions.items():
        if portion <= 0:
            continue
        stored = _resource_symbol(resource, symbol)
        if _has_entry(conn, venue, account_fp, stored, resource, "trade", source_id, "exposure"):
            continue
        _insert_entry(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=stored,
            resource=resource,
            source="trade",
            source_id=source_id,
            entry_kind="exposure",
            amount=_text_amount(portion),
            state="open",
            event_ts=None,
            now_ms=now_ms,
        )
    return mismatch


def book_fill(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    fill: Fill,
    now_ms: int,
    settings: LedgerSettings | None = None,
    alert: AlertHook | None = None,
) -> LedgerResult:
    """Move one fill from its intent reservation to exposure, and book the cash segment.

    The entry-fee reduction and the realised row are the same transaction when
    the reservation can absorb the fill. Cash and exposure are deduped
    separately: an existing realised row skips only the cash insert, and the
    reservation moves to exposure once. A released reservation, a missing
    reservation, or an over-consume still books the realised row and the
    exposure, alerts ``book_mismatch``, and does not drive a reservation
    negative or reopen a released one. An incomplete fee or an unmapped order
    writes nothing. One fill does not move ``applied`` across a gap; a later
    scan advances it over the contiguous booked Quick prefix.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    wall = _ms(now_ms, "now_ms")
    if type(fill.trade_id) is not int or fill.trade_id < 0:
        raise ValueError("trade_id")
    if type(fill.event_ts_ms) is not int:
        raise TypeError("event_ts_ms")
    portions: dict[str, Decimal] = {}
    raws = {
        "risk": fill.risk,
        "margin": fill.margin,
        "slot": fill.slot,
        "algo_slot": fill.algo_slot,
    }
    for resource, raw in raws.items():
        parsed = _decimal(raw, signed=False)
        if parsed is None:
            return LedgerResult(False, "amount")
        portions[resource] = parsed
    fee_part = _decimal(fill.entry_fee_risk, signed=False)
    if fee_part is None:
        return LedgerResult(False, "amount")
    try:
        with _ledger_tx(conn, resolved):
            intent = _intent_for_order(conn, venue_s, account_s, symbol_s, _text(fill.order_id, "order_id"))
            if intent is None:
                raise _Refused(LedgerResult(False, "unmapped"))
            source_id = _scoped_id(symbol_s, str(fill.trade_id))
            cash_booked = _has_entry(
                conn, venue_s, account_s, symbol_s, "risk", "trade", source_id, "realised"
            )
            present = [
                resource
                for resource, portion in portions.items()
                if portion > 0
                and _has_entry(
                    conn,
                    venue_s,
                    account_s,
                    _resource_symbol(resource, symbol_s),
                    resource,
                    "trade",
                    source_id,
                    "exposure",
                )
            ]
            needed = [resource for resource, portion in portions.items() if portion > 0]
            amount: str | None = None
            if not cash_booked:
                priced, other = net_trade_amount(
                    fill.realized_pnl,
                    fill.commission,
                    fill.commission_asset,
                    fill.asset_price,
                )
                if other is not None or priced is None:
                    raise _Refused(LedgerResult(False, "fee_incomplete"))
                amount = priced
            if cash_booked and len(present) == len(needed):
                raise _Refused(LedgerResult(False, "duplicate"))
            if not cash_booked and present:
                raise _Refused(LedgerResult(False, "duplicate"))
            mismatch = _move_reservation_to_exposure(
                conn,
                venue=venue_s,
                account_fp=account_s,
                symbol=symbol_s,
                intent_id=intent,
                source_id=source_id,
                portions=portions,
                fee_part=fee_part,
                terminal=fill.terminal,
                now_ms=wall,
            )
            if amount is not None:
                _insert_realised(
                    conn,
                    venue=venue_s,
                    account_fp=account_s,
                    symbol=symbol_s,
                    trade_id=fill.trade_id,
                    amount=amount,
                    event_ts=fill.event_ts_ms,
                    now_ms=wall,
                )
            _advance_applied(conn, venue_s, account_s, symbol_s, fill.trade_id, wall)
            if mismatch is not None:
                _alert(alert, "book_mismatch", "book_fill", mismatch)
        return LedgerResult(True, "booked")
    except _Refused as refused:
        return refused.result
    except sqlite3.Error:
        _rollback_quietly(conn)
        _alert(alert, "db", "book_fill")
        return LedgerResult(False, "db_failed")


def _advance_applied(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    trade_id: int,
    now_ms: int,
    *,
    quick_ids: tuple[int, ...] | None = None,
) -> None:
    """Move ``applied`` only across a contiguous booked Quick prefix.

    A single fill passes no ``quick_ids`` and does not raise ``applied``, so an
    id gap cannot hide an unbooked Quick trade. A scan passes the Quick ids it
    saw. Dedup stays on the trade id.
    """
    marks = _watermark_tuple(conn, venue, account_fp, symbol)
    current = _applied(marks)
    if quick_ids is None:
        new_applied = current
    else:
        booked = _booked_trade_ids(conn, venue, account_fp, symbol)
        new_applied = _prefix_applied(current, quick_ids, booked)
    last = _last_known(marks)
    if trade_id > last:
        last = trade_id
    _upsert_watermark(
        conn,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        stream="trades",
        server_ts=now_ms,
        last_trade_id=last,
        applied_trade_id=new_applied,
        now_ms=now_ms,
    )


def release_remainder(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    status: str,
    now_ms: int,
    settings: LedgerSettings | None = None,
    executed_qty: str = "0",
    trade_ids: tuple[int, ...] = (),
) -> LedgerResult:
    """Release open reservations for one intent when the entry is terminal by query.

    Does not read the exchange and does not book fills. Fail closed: a positive
    ``executed_qty`` is refused (``fills_unbooked``) unless every id in
    ``trade_ids`` already has a realised row. An empty id list with a positive
    quantity is refused. Callers book the fills first. ``executed_qty`` of ``0``
    is an unfilled cancel and may release the remainder. A non-terminal status
    writes nothing. Lease expiry alone does not call this.
    """
    resolved = resolve_ledger_settings(settings, conn)
    if type(status) is not str or status not in TERMINAL_STATUSES:
        return LedgerResult(False, "not_terminal")
    qty = _decimal(executed_qty, signed=False)
    if qty is None:
        return LedgerResult(False, "amount")
    if type(trade_ids) is not tuple:
        raise TypeError("trade_ids")
    for trade_id in trade_ids:
        if type(trade_id) is not int or trade_id < 0:
            raise ValueError("trade_ids")
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    intent_s = _text(intent_id, "intent_id")
    wall = _ms(now_ms, "now_ms")
    try:
        with _ledger_tx(conn, resolved):
            if qty > 0:
                if not trade_ids:
                    return LedgerResult(False, "fills_unbooked")
                for trade_id in trade_ids:
                    if not _has_entry(
                        conn,
                        venue_s,
                        account_s,
                        symbol_s,
                        "risk",
                        "trade",
                        _scoped_id(symbol_s, str(trade_id)),
                        "realised",
                    ):
                        return LedgerResult(False, "fills_unbooked")
            updated = conn.execute(
                """
                UPDATE assist_quick_ledger_entry
                SET state='released', updated_at_ms=?
                WHERE venue=? AND account_fp=? AND source='intent' AND source_id=?
                  AND entry_kind='reservation' AND state='open'
                  AND (symbol=? OR symbol='')
                """,
                (wall, venue_s, account_s, intent_s, symbol_s),
            )
            if updated.rowcount == 0:
                return LedgerResult(False, "none")
        return LedgerResult(True, "released")
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")


def book_income(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    income: Income,
    now_ms: int,
    settings: LedgerSettings | None = None,
    alert: AlertHook | None = None,
) -> LedgerResult:
    """Insert one funding row as ``source=income``, ``entry_kind=realised``, ``state=consumed``."""
    resolved = resolve_ledger_settings(settings, conn)
    amount = _decimal(income.amount, signed=True)
    if amount is None or type(income.event_ts_ms) is not int:
        return LedgerResult(False, "income_incomplete")
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(income.symbol)
    tran = _scoped_id(symbol_s, _text(income.tran_id, "tran_id"))
    wall = _ms(now_ms, "now_ms")
    try:
        with _ledger_tx(conn, resolved):
            if _has_entry(conn, venue_s, account_s, symbol_s, "risk", "income", tran, "realised"):
                raise _Refused(LedgerResult(False, "duplicate"))
            _insert_entry(
                conn,
                venue=venue_s,
                account_fp=account_s,
                symbol=symbol_s,
                resource="risk",
                source="income",
                source_id=tran,
                entry_kind="realised",
                amount=_text_amount(amount),
                state="consumed",
                event_ts=income.event_ts_ms,
                now_ms=wall,
            )
        return LedgerResult(True, "booked")
    except _Refused as refused:
        return refused.result
    except sqlite3.Error:
        _rollback_quietly(conn)
        _alert(alert, "db", "book_income")
        return LedgerResult(False, "db_failed")


def apply_new_trades(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    reader: LedgerReader,
    now_ms: int,
    settings: LedgerSettings | None = None,
    alert: AlertHook | None = None,
    generation_start_trade_id: int = 0,
) -> LedgerResult:
    """Apply Quick trades above the watermark and the generation start, once each.

    Reads happen first. Main trades are skipped: they do not roll the batch
    back and they do not make a fee incomplete. A trade that already has a
    realised row is not priced again. The fill transfer matches ``book_fill``:
    a released or missing reservation still writes exposure and alerts
    ``book_mismatch``, and an over-consume clamps without rolling the batch
    back. A missing ``risk_u`` uses the open reservation for risk. A present
    ``risk_u`` sets that risk portion and still moves margin, slot, and
    algo_slot. ``applied`` advances only over the contiguous booked Quick prefix.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    symbol_s = _symbol(symbol)
    wall = _ms(now_ms, "now_ms")
    if type(generation_start_trade_id) is not int or generation_start_trade_id < 0:
        raise ValueError("generation_start_trade_id")
    _guard("user_trades")
    rows = reader.user_trades(symbol=symbol_s, from_id=None)
    trades = _parse_trades(list(rows))
    if trades is None:
        return LedgerResult(False, "trade")
    try:
        with _ledger_tx(conn, resolved):
            applied = _applied(_watermark_tuple(conn, venue_s, account_s, symbol_s))
            order_ids, client_ids = _quick_ids(conn, venue_s, account_s)
            quick_ids: list[int] = []
            for trade in trades:
                counted, failed = _settle_trade(
                    conn,
                    trade,
                    venue=venue_s,
                    account_fp=account_s,
                    symbol=symbol_s,
                    now_ms=wall,
                    applied=applied,
                    generation_start=generation_start_trade_id,
                    trade_ceiling=None,
                    order_ids=order_ids,
                    client_ids=client_ids,
                    alert=alert,
                    op="apply_new_trades",
                )
                if failed is not None:
                    raise _Refused(failed)
                if counted:
                    quick_ids.append(trade.trade_id)
            if quick_ids:
                last_quick = 0
                for seen_id in quick_ids:
                    if seen_id > last_quick:
                        last_quick = seen_id
                frozen = _attempt_missing_exchange_id(conn, venue_s, account_s, symbol_s)
                _advance_applied(
                    conn,
                    venue_s,
                    account_s,
                    symbol_s,
                    last_quick,
                    wall,
                    quick_ids=None if frozen else tuple(quick_ids),
                )
        return LedgerResult(True, "applied")
    except _Refused as refused:
        return refused.result
    except sqlite3.Error:
        _rollback_quietly(conn)
        _alert(alert, "db", "apply_new_trades")
        return LedgerResult(False, "db_failed")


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
                # A ban must not move the stamp the cooldown ladder is read from.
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


def _order_id_text(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("orderId", payload.get("order_id"))
    if type(raw) is int and not isinstance(raw, bool) and raw >= 0:
        return str(raw)
    if type(raw) is str and raw.strip().isdigit():
        return raw.strip()
    return None


def _attach_missing_orders(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    now_ms: int,
) -> str | None:
    """Attach exchange order ids for attempts that could have a fill.

    Returns the first adopt failure. A blank exchange id is missing and is
    still looked up. A failed adopt is not ignored.

    ``REJECTED`` cannot have a fill, so it is not queried. ``FILLED``,
    ``CANCELED``, and ``EXPIRED`` are queried even when terminal, because the
    exchange order id may never have been stored. An aborted attempt and a
    PLANNED row that was never used are not queried. The lookup is a regular
    order: algo legs are not looked up by client id in this PR. It runs before
    the ledger transaction. The repo writes the attempt row.
    """
    wanted = set(symbols)
    rows = conn.execute(
        """
        SELECT symbol, intent_id, leg, client_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
          AND leg != 'cancel'
          AND client_order_id IS NOT NULL AND client_order_id != ''
          AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
          AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
          AND state != 'ABORTED'
          AND NOT (state = 'PLANNED' AND planned_used = 0)
        """,
        (venue, account_fp),
    ).fetchall()
    for row in rows:
        symbol = str(row["symbol"])
        if symbol not in wanted:
            continue
        client_id = str(row["client_order_id"])
        _guard("query_order")
        payload = reader.query_order(symbol=symbol, orig_client_order_id=client_id)
        order_id = _order_id_text(payload)
        if order_id is None or not isinstance(payload, dict):
            continue
        raw_status = payload.get("status")
        status = raw_status if type(raw_status) is str else None
        adopted = adopt_late_order(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            exchange_order_id=order_id,
            algo=False,
            intent_id=str(row["intent_id"]),
            leg=str(row["leg"]),
            now_ms=now_ms,
            client_order_id=client_id,
            status=status,
        )
        if not adopted.ok:
            return adopted.reason
    return None


def repair_ledger(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    reader: LedgerReader,
    now_ms: int,
    generation_start_amt: str = "0",
    generation_start_trade_id: int = 0,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Rebuild snapshot watermarks from injected reads. Does not create reservations.

    An attempt whose exchange order id was never stored is looked up by its
    planned client id before the transaction, then attached through the repo.
    """
    resolved = resolve_ledger_settings(settings, conn)
    venue_s = _venue(venue)
    account_s = _text(account_fp, "account_fp")
    wall = _ms(now_ms, "now_ms")
    start_amt = _decimal(generation_start_amt, signed=True)
    if start_amt is None:
        return LedgerResult(False, "amount")
    if not symbols:
        raise ValueError("symbols")
    prepared: list[tuple[str, _Pre]] = []
    for symbol in symbols:
        symbol_s = _symbol(symbol)
        pre = _pread(
            conn,
            reader,
            resolved,
            venue=venue_s,
            account_fp=account_s,
            symbol=symbol_s,
            generation_start_amt=start_amt,
            generation_start_trade_id=generation_start_trade_id,
        )
        if isinstance(pre, LedgerResult):
            _alert(alert, "snapshot", "repair")
            return pre
        prepared.append((symbol_s, pre))
    failed = _attach_missing_orders(
        conn,
        reader,
        venue=venue_s,
        account_fp=account_s,
        symbols=tuple(symbol_s for symbol_s, _pre in prepared),
        now_ms=wall,
    )
    if failed is not None:
        _alert(alert, "adopt_failed", "repair", failed)
        return LedgerResult(False, "adopt_failed")
    try:
        with _ledger_tx(conn, resolved):
            for symbol_s, pre in prepared:
                marks = _watermark_tuple(conn, venue_s, account_s, symbol_s)
                snap = _apply_snapshot(
                    conn,
                    pre,
                    venue=venue_s,
                    account_fp=account_s,
                    symbol=symbol_s,
                    now_ms=wall,
                    marks=marks,
                    generation_start=generation_start_trade_id,
                    alert=alert,
                )
                if isinstance(snap, LedgerResult):
                    raise _Refused(snap)
                _book_incomes(
                    conn,
                    pre.incomes,
                    venue=venue_s,
                    account_fp=account_s,
                    now_ms=wall,
                )
        return LedgerResult(True, "repaired")
    except _Refused as refused:
        return refused.result
    except sqlite3.Error:
        _rollback_quietly(conn)
        _alert(alert, "db", "repair")
        return LedgerResult(False, "db_failed")


# Keep the documented sets referenced so a rename cannot drop them.
_DOCUMENTED_SETS: tuple[object, ...] = (
    _ALLOWED_LITERALS,
    _RESOURCES,
    _OPEN_KINDS,
    _SYMBOL_RESOURCES,
)
