"""Build an account snapshot from payloads the caller already fetched.

No I/O and no HTTP. ``None`` for a section means that fetch failed or did
not run. Wallet figures use ``totalWalletBalance`` when an account summary
is supplied, otherwise the USDT balance row. Protective coverage,
``order_sections_present``, reserved margin, and ``complete`` are derived
here. Callers cannot pass those flags in.

Working orders are classified by the allowlist in ``_classify_order``.
A row that allowlist does not recognise is unknown: the book is incomplete
and cannot be sized. There is no ignore path and no assumed reduce-only.

This repo places protective stops through ``POST /fapi/v1/algoOrder`` as
well as regular ``/fapi/v1/order`` stops, so open algo orders are a
required section. ``assist_exchange_stop`` is not a coverage source.

``priceProtect`` is not coverage. A missing key, bool ``False``, and the
strings ``false`` and ``FALSE`` are unprotected. Bool ``True``, a true
string, or any other present value makes that row unknown.

``closePosition`` and ``reduceOnly`` are absent, valid, or invalid.
``jarvise_assist`` reads them as JSON bools and as ``true`` / ``false``
strings (``execute.py`` sends the string ``true``). Numbers, blanks, and
any other present value are invalid. Invalid flags are not false.

``AccountPosition.isolated_margin`` is the conservative isolated
commitment. For an isolated position it is the verified ``isolatedWallet``
(wallet collateral, not unrealized PnL), or the larger of that wallet and
``isolatedMargin`` when both are present. A missing or invalid wallet is
unknown commitment. S3 then treats the position as unknown risk. Cross
positions still store parsed ``isolatedMargin`` only.

Section fetch times wider than ``ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS``
are ``fetch_spread``. Each fetch stamp is the request-send time, and
every supplied section needs its own receive time. A missing receive,
or a receive earlier than its send, is ``order_window``. An optional
second order read must match the first working-order identity, state,
and quantity, and must carry its own receive times. The position read
must sit between the two order reads. With no second read, the position
request must be strictly later than both order receives. An equal send
and receive is allowed. An equal position send and order receive is
``order_window``. One protective order covers the position only with its
own quantity or its own close-all flag.

A conflicting row, an alias conflict, or any other unknown row is not
dropped as terminal, including on the second read. That read is
classified with the same pipeline, and its uncertainty is part of
``complete``.

``timeInForce`` and the expiry, trailing, and zero-price controls are
absent, valid, or invalid. Invalid controls are an unknown order shape.
Numeric zero in any finite form is zero, not invalid.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
from typing import TypeVar, cast

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_SCHEMA,
    ACCOUNT_SNAPSHOT_VERSION,
    SECTION_NAMES,
    AccountSnapshotError,
    SnapshotNumberError,
    _ascii_int,
    _bytes_match_digest,
    _cmp,
    _exact_apply,
    _exact_sub,
    _issue_seal,
    _limits,
    _parse_decimal,
    _positions_follow_orders,
    _public_data_reason,
    _receives_follow_sends,
    _reread_window_ok,
    _reserved_margin,
    _sealed_bytes,
    _spread_exceeds,
    _spread_stamps,
    bind_snapshot_limits,
    sealed_document_bytes,
)
from jarvise_trader.account_snapshot import (
    _text as _format_decimal,
)
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.read_settings import (
    catalog_bool,
    catalog_float,
    catalog_int,
    catalog_rate_map,
    require_settings,
)
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import SourceError, require_symbol

_ACTIVE_STATUSES = frozenset({"NEW", "PARTIALLY_FILLED"})
_ENTRY_TYPES = frozenset({"LIMIT", "MARKET"})
_STOP_LIKE = frozenset({"STOP", "STOP_MARKET", "TRAILING_STOP_MARKET"})
_ROW_SECTIONS = tuple(name for name in SECTION_NAMES if name != "account_summary")
_TERMINAL_REGULAR = frozenset({"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "FILLED", "REJECTED"})
_TERMINAL_ALGO = _TERMINAL_REGULAR | frozenset({"CANCELLED", "FINISHED"})
_EXECUTED_KEYS = ("executedQty", "cumQty")


@dataclass(frozen=True, slots=True)
class _Allow:
    """One positively recognised working shape."""

    source: str
    otype: str
    statuses: frozenset[str]
    role: str


# Reviewers: this tuple is the whole allowlist. A working row that matches
# none of these lines is unknown, after duplicate and alias reconciliation.
_ALLOW: tuple[_Allow, ...] = (
    _Allow("algo_orders", "STOP_MARKET", frozenset({"NEW"}), "protective"),
    _Allow("open_orders", "STOP_MARKET", frozenset({"NEW", "PARTIALLY_FILLED"}), "protective"),
    _Allow("algo_orders", "TRAILING_STOP_MARKET", frozenset({"NEW"}), "protective"),
    _Allow("open_orders", "TRAILING_STOP_MARKET", frozenset({"NEW", "PARTIALLY_FILLED"}), "protective"),
    _Allow("algo_orders", "TAKE_PROFIT_MARKET", frozenset({"NEW"}), "take_profit"),
    _Allow("open_orders", "TAKE_PROFIT_MARKET", frozenset({"NEW"}), "take_profit"),
    _Allow("open_orders", "LIMIT", _ACTIVE_STATUSES, "entry"),
    _Allow("open_orders", "MARKET", _ACTIVE_STATUSES, "entry"),
    _Allow("algo_orders", "LIMIT", _ACTIVE_STATUSES, "entry"),
    _Allow("algo_orders", "MARKET", _ACTIVE_STATUSES, "entry"),
)


class _Kind(Enum):
    PROTECTIVE_ALGO = "protective_algo"
    PROTECTIVE_REGULAR = "protective_regular"
    PLAIN_ENTRY = "plain_entry"
    TAKE_PROFIT = "take_profit"
    ORPHAN = "orphan"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


class _Flag(Enum):
    """Parsed ``closePosition`` or ``reduceOnly``. Absent is not false."""

    ABSENT = "absent"
    TRUE = "true"
    FALSE = "false"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class OrderClass:
    """How one reconciled order row counts toward the book."""

    kind: _Kind
    reasons: tuple[str, ...]
    remaining: Decimal | None
    close_position: bool
    protective_looking: bool


@dataclass(frozen=True, slots=True)
class _Facts:
    symbol: str | None
    book_side: str | None
    otype: str | None
    reduce_only: _Flag
    close_position: _Flag
    position_side: str | None
    position_side_present: bool
    orig: Decimal | None
    executed: Decimal | None
    executed_state: str
    qty_state: str
    trigger: Decimal | None
    trigger_state: str
    entry_price: Decimal | None
    entry_state: str
    seen_ms: int
    source: str
    identity: str | None
    status: str | None
    status_state: str
    type_state: str
    alias_conflict: bool
    conflict: bool
    shape_bad: bool
    price_protect: str
    working_type: str
    activated: str


_T = TypeVar("_T")
# Binance USD-M ``timeInForce`` on ``/fapi/v1/openOrders`` and algo orders:
# GTC, IOC, FOK, GTX, GTD. GTD stays unknown. Assist never sends the field
# (no ``timeInForce`` in ``jarvise_assist``). Exact strings only.
_TIME_IN_FORCE_OK = frozenset({"GTC", "IOC", "FOK", "GTX"})


class _Control(Enum):
    """One control field: the key is missing, the value parses, or it does not."""

    ABSENT = "absent"
    VALID = "valid"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True, repr=False)
class AccountSnapshotBuild:
    """A sealed document, or no bytes when nothing can be published.

    ``document`` is a detached copy. The writer stores ``_body`` and refuses
    a hand-built instance, a replaced seal, and a seal copied onto other bytes.
    """

    reason: str
    _body: bytes | None = field(default=None, repr=False, compare=False)
    _digest: str | None = field(default=None, repr=False, compare=False)
    _seal: object = field(default=None, repr=False, compare=False)
    _loose: dict[str, object] | None = field(default=None, repr=False, compare=False)

    def __init__(
        self,
        document: dict[str, object] | None = None,
        reason: str = "ok",
        _seal: object = None,
        _body: bytes | None = None,
        _digest: str | None = None,
        _loose: dict[str, object] | None = None,
    ) -> None:
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "_body", _body)
        object.__setattr__(self, "_digest", _digest)
        object.__setattr__(self, "_seal", _seal)
        if _body is None and isinstance(document, dict) and _loose is None:
            object.__setattr__(self, "_loose", copy.deepcopy(document))
        else:
            object.__setattr__(self, "_loose", _loose)

    @property
    def document(self) -> dict[str, object] | None:
        if self._body is not None:
            parsed = json.loads(self._body.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed
            return None
        if self._loose is None:
            return None
        return copy.deepcopy(self._loose)

    @property
    def usable(self) -> bool:
        return self.document is not None

    def __repr__(self) -> str:
        return f"AccountSnapshotBuild(reason={self.reason!r}, usable={self.usable})"


@dataclass(frozen=True, slots=True)
class _Config:
    leverage_state: str
    leverage: int | None
    mode_state: str
    mode: str | None


@dataclass(frozen=True, slots=True)
class _Cover:
    stop: Decimal | None
    stop_qty: Decimal | None
    close_position: bool
    reasons: tuple[str, ...]
    guards: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class _Opened:
    symbol: str
    side: str
    qty: Decimal
    entry: Decimal
    mark: Decimal | None
    liquidation_price: Decimal | None
    leverage: int | None
    margin_mode: str | None
    isolated_margin: Decimal | None
    position_side: str | None
    margin_asset: str | None
    reasons: tuple[str, ...]


def build_account_snapshot(
    *,
    balance_rows: Sequence[Mapping[str, object]] | None,
    position_rows: Sequence[Mapping[str, object]] | None,
    open_order_rows: Sequence[Mapping[str, object]] | None,
    algo_order_rows: Sequence[Mapping[str, object]] | None,
    fetched_at_ms: Mapping[str, int],
    written_at_ms: int,
    symbol_config_rows: Sequence[Mapping[str, object]] | None = None,
    leverage_bracket_rows: Sequence[Mapping[str, object]] | None = None,
    pause_active: bool | None = None,
    pause_reason: str | None = None,
    x4_mode: str | None = None,
    x4_remaining: int | None = None,
    risk_pct: float | None = None,
    maintenance_margin_rate: float | None = None,
    liquidation_fee_rate: float | None = None,
    new_margin_mode: str | None = None,
    open_order_rows_after: Sequence[Mapping[str, object]] | None = None,
    algo_order_rows_after: Sequence[Mapping[str, object]] | None = None,
    open_orders_after_ms: int | None = None,
    algo_orders_after_ms: int | None = None,
    open_orders_after_recv_ms: int | None = None,
    algo_orders_after_recv_ms: int | None = None,
    received_at_ms: Mapping[str, int] | None = None,
    account_summary: Mapping[str, object] | None = None,
    account_summary_ms: int | None = None,
    account_summary_recv_ms: int | None = None,
    multi_assets_mode: bool | None = None,
    dual_side_position: bool | None = None,
    settings: TraderSettings | None = None,
) -> AccountSnapshotBuild:
    """Derive one snapshot. A missing USDT balance publishes nothing.

    Numeric inputs may be the decimal strings Binance returns. Leverage is
    never computed from notional or margin.
    """
    loaded = load_trader_settings(None, quiet=True) if settings is None else require_settings(settings)
    try:
        with bind_snapshot_limits(loaded):
            return _build_with_limits(
                balance_rows=balance_rows,
                position_rows=position_rows,
                open_order_rows=open_order_rows,
                algo_order_rows=algo_order_rows,
                fetched_at_ms=fetched_at_ms,
                written_at_ms=written_at_ms,
                symbol_config_rows=symbol_config_rows,
                leverage_bracket_rows=leverage_bracket_rows,
                pause_active=pause_active,
                pause_reason=pause_reason,
                x4_mode=x4_mode,
                x4_remaining=x4_remaining,
                risk_pct=risk_pct,
                maintenance_margin_rate=maintenance_margin_rate,
                liquidation_fee_rate=liquidation_fee_rate,
                new_margin_mode=new_margin_mode,
                open_order_rows_after=open_order_rows_after,
                algo_order_rows_after=algo_order_rows_after,
                open_orders_after_ms=open_orders_after_ms,
                algo_orders_after_ms=algo_orders_after_ms,
                open_orders_after_recv_ms=open_orders_after_recv_ms,
                algo_orders_after_recv_ms=algo_orders_after_recv_ms,
                received_at_ms=received_at_ms,
                account_summary=account_summary,
                account_summary_ms=account_summary_ms,
                account_summary_recv_ms=account_summary_recv_ms,
                multi_assets_mode=multi_assets_mode,
                dual_side_position=dual_side_position,
                settings=loaded,
            )
    except SnapshotNumberError:
        return _unusable("bad_number")
    except (ValueError, TypeError, OverflowError) as exc:
        reason = _public_data_reason(exc, default="bad_number")
        if reason == "settings_type":
            raise
        if reason == "bad_setting":
            raise AccountSnapshotError(reason) from None
        return _unusable(reason)


def _build_with_limits(
    *,
    balance_rows: Sequence[Mapping[str, object]] | None,
    position_rows: Sequence[Mapping[str, object]] | None,
    open_order_rows: Sequence[Mapping[str, object]] | None,
    algo_order_rows: Sequence[Mapping[str, object]] | None,
    fetched_at_ms: Mapping[str, int],
    written_at_ms: int,
    symbol_config_rows: Sequence[Mapping[str, object]] | None = None,
    leverage_bracket_rows: Sequence[Mapping[str, object]] | None = None,
    pause_active: bool | None = None,
    pause_reason: str | None = None,
    x4_mode: str | None = None,
    x4_remaining: int | None = None,
    risk_pct: float | None = None,
    maintenance_margin_rate: float | None = None,
    liquidation_fee_rate: float | None = None,
    new_margin_mode: str | None = None,
    open_order_rows_after: Sequence[Mapping[str, object]] | None = None,
    algo_order_rows_after: Sequence[Mapping[str, object]] | None = None,
    open_orders_after_ms: int | None = None,
    algo_orders_after_ms: int | None = None,
    open_orders_after_recv_ms: int | None = None,
    algo_orders_after_recv_ms: int | None = None,
    received_at_ms: Mapping[str, int] | None = None,
    account_summary: Mapping[str, object] | None = None,
    account_summary_ms: int | None = None,
    account_summary_recv_ms: int | None = None,
    multi_assets_mode: bool | None = None,
    dual_side_position: bool | None = None,
    settings: TraderSettings | None = None,
) -> AccountSnapshotBuild:
    loaded = require_settings(settings)
    cap = catalog_int(loaded, "ACCOUNT_SNAPSHOT_MAX_ROWS")
    supplied = {
        "balance": balance_rows,
        "positions": position_rows,
        "open_orders": open_order_rows,
        "algo_orders": algo_order_rows,
        "symbol_config": symbol_config_rows,
        "leverage_brackets": leverage_bracket_rows,
    }
    tables: dict[str, list[Mapping[str, object]] | None] = {}
    for name in _ROW_SECTIONS:
        raw = supplied[name]
        if raw is None:
            tables[name] = None
            continue
        rows = _as_rows(raw)
        if isinstance(rows, str):
            return _unusable(rows)
        if len(rows) > cap:
            return _unusable("too_many_rows")
        tables[name] = rows
    if isinstance(written_at_ms, bool) or not isinstance(written_at_ms, int) or written_at_ms < 0:
        return _unusable("bad_time")
    times = _fetch_times(
        fetched_at_ms,
        {name: tables[name] is not None for name in _ROW_SECTIONS},
        written_at_ms,
    )
    if isinstance(times, str):
        return _unusable(times)
    present = {name: tables[name] is not None for name in _ROW_SECTIONS}
    received = _fetch_times(received_at_ms, present, written_at_ms, allow_missing=True)
    if isinstance(received, str):
        return _unusable(received)
    summary_clock = _summary_clock(
        account_summary,
        account_summary_ms,
        account_summary_recv_ms,
        written_at_ms,
    )
    if summary_clock in {"bad_time", "future_time"}:
        return _unusable(summary_clock)
    summary_on = False
    if isinstance(summary_clock, tuple):
        times["account_summary"] = summary_clock[0]
        received["account_summary"] = summary_clock[1]
        present["account_summary"] = True
        summary_on = True
    if multi_assets_mode is not None and not isinstance(multi_assets_mode, bool):
        return _unusable("bad_status")
    if dual_side_position is not None and not isinstance(dual_side_position, bool):
        return _unusable("bad_status")
    balance = tables["balance"]
    if balance is None:
        return _unusable("missing_balance")
    wallet = _usdt(balance)
    if isinstance(wallet, str):
        return _unusable(wallet)
    status = _caller_status(
        pause_active=pause_active,
        pause_reason=pause_reason,
        x4_mode=x4_mode,
        x4_remaining=x4_remaining,
        risk_pct=risk_pct,
        maintenance_margin_rate=maintenance_margin_rate,
        liquidation_fee_rate=liquidation_fee_rate,
        new_margin_mode=new_margin_mode,
    )
    if isinstance(status, str):
        return _unusable(status)
    reasons: list[str] = []
    if summary_clock == "order_window":
        reasons.append("order_window")
    if not _receives_follow_sends(present, times, received):
        reasons.append("order_window")
    configs = _configs(tables["symbol_config"])
    if isinstance(configs, str):
        return _unusable(configs)
    maintenance, bracket_reason = _maintenance(tables["leverage_brackets"], status.maintenance)
    if bracket_reason is not None:
        reasons.append(bracket_reason)
        maintenance = None
    opened, fatal = _open_positions(tables["positions"], configs)
    if fatal is not None:
        return _unusable(fatal)
    if tables["positions"] is None:
        reasons.append("missing_positions")
    else:
        for position in opened:
            reasons.extend(position.reasons)
    working = _parse_orders(
        tables["open_orders"],
        tables["algo_orders"],
        times,
    )
    if tables["open_orders"] is None:
        reasons.append("missing_open_orders")
    if tables["algo_orders"] is None:
        reasons.append("missing_algo_orders")
    settled = _settle_orders(working)
    reread = _sandwich(
        open_order_rows_after,
        algo_order_rows_after,
        open_orders_after_ms,
        algo_orders_after_ms,
        written_at_ms,
        cap,
    )
    if isinstance(reread, str):
        return _unusable(reread)
    hedge = _mode_hedge(dual_side_position, opened)
    judged = tuple((row, _classify_order(row, opened, hedge)) for row in settled)
    reasons.extend(_unknown_reason_list(judged))
    if reread is not None:
        reasons.extend(_unknown_reason_list(_judge(reread.orders, opened, hedge)))
        if not _orders_same(settled, reread.orders):
            reasons.append("orders_changed")
    crossed = _crossed_symbols(judged, opened)
    if crossed:
        reasons.append("conflicting_order")
    section_flags = {name: tables[name] is not None for name in _ROW_SECTIONS}
    section_flags["account_summary"] = summary_on
    reread_pair = None if reread is None else (reread.open_ms, reread.algo_ms)
    reread_recv, recv_problem = _reread_recv(
        reread_pair,
        open_orders_after_recv_ms,
        algo_orders_after_recv_ms,
        written_at_ms,
    )
    if recv_problem == "bad_time":
        return _unusable("bad_time")
    if recv_problem == "order_window":
        reasons.append("order_window")
    spread = catalog_int(loaded, "ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS")
    if _spread_exceeds(_spread_stamps(section_flags, times, reread_pair, received, reread_recv), spread):
        reasons.append("fetch_spread")
    order_sections = ("positions", "open_orders", "algo_orders")
    orders_present = all(tables[name] is not None for name in order_sections)
    if (
        catalog_bool(loaded, "ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ")
        and orders_present
        and reread_pair is None
    ):
        reasons.append("missing_second_read")
    window_bad = reread_pair is not None and not _reread_window_ok(received, reread_pair)
    if orders_present and not _positions_follow_orders(times, received):
        window_bad = True
    if window_bad:
        reasons.append("order_window")
    if multi_assets_mode is None:
        reasons.append("multi_assets_unknown")
    elif multi_assets_mode is True:
        reasons.append("multi_assets_mode")
    if dual_side_position is True:
        reasons.append("hedge_mode")
    fee_check = _resolve_fee(loaded, opened, status.liquidation_fee)
    if isinstance(fee_check, str):
        return _unusable(fee_check)
    fee_rate, fee_by_symbol, fee_warnings = fee_check
    wallet_check = _wallet_figures(
        loaded,
        wallet,
        account_summary if summary_on else None,
        multi_assets_mode is not False,
    )
    if isinstance(wallet_check, str):
        return _unusable(wallet_check)
    wallet_amount, available_amount, balance_warnings = wallet_check
    warnings = _trigger_warnings(judged)
    warnings.extend(_orphan_warnings(judged))
    if reread is not None:
        reread_judged = _judge(reread.orders, opened, hedge)
        warnings.extend(_trigger_warnings(reread_judged))
        warnings.extend(_orphan_warnings(reread_judged))
    warnings.extend(fee_warnings)
    warnings.extend(balance_warnings)
    pending = _pending(judged, configs)
    position_rows_out: list[dict[str, object]] = []
    if tables["positions"] is not None:
        for position in opened:
            cover = _coverage(position, judged, crossed)
            reasons.extend(cover.reasons)
            rate = fee_by_symbol.get(position.symbol, fee_rate)
            position_rows_out.append(_position_dict(position, cover, times["positions"], rate))
    unique = tuple(dict.fromkeys(reasons))
    orders_flag = tables["open_orders"] is not None and tables["algo_orders"] is not None
    complete = not unique
    document: dict[str, object] = {
        "schema": ACCOUNT_SNAPSHOT_SCHEMA,
        "version": ACCOUNT_SNAPSHOT_VERSION,
        "written_at_ms": written_at_ms,
        "generated_at_ms": written_at_ms,
        "as_of_ms": min(times.values()),
        "equity_as_of_ms": times["account_summary"] if summary_on else times["balance"],
        "wallet_usdt": _text(wallet_amount),
        "available_usdt": _text(available_amount),
        "positions": position_rows_out,
        "pending_orders": [_pending_dict(item) for item in pending],
        "order_sections_present": orders_flag,
        "complete": complete,
        "incomplete_reasons": sorted(unique),
        "warnings": sorted(set(warnings)),
        "sections": {name: section_flags[name] for name in SECTION_NAMES},
        "multi_assets_mode": multi_assets_mode,
        "fetched_at_ms": {name: stamp for name, stamp in times.items()},
        "received_at_ms": {name: stamp for name, stamp in received.items()},
        "pause_active": status.pause_active,
        "pause_reason": status.pause_reason,
        "x4_mode": status.x4_mode,
        "x4_remaining": status.x4_remaining,
        "risk_pct": None if status.risk_pct is None else _text(status.risk_pct),
        "maintenance_margin_rate": None if maintenance is None else _text(maintenance),
        "liquidation_fee_rate": _text(fee_rate),
        "new_margin_mode": status.new_margin_mode,
        "order_reread_ms": None
        if reread_pair is None
        else {"algo_orders": reread_pair[1], "open_orders": reread_pair[0]},
        "order_reread_recv_ms": None
        if reread_recv is None
        else {"algo_orders": reread_recv[1], "open_orders": reread_recv[0]},
    }
    body, digest = sealed_document_bytes(document)
    return AccountSnapshotBuild(
        reason="ok" if complete else "incomplete",
        _body=body,
        _digest=digest,
        _seal=_issue_seal(body),
    )


def is_resting_entry(
    row: Mapping[str, object],
    source: str,
    settings: TraderSettings,
) -> bool:
    """True when this raw row is a resting entry under the builder's allowlist.

    ``source`` is ``open_orders`` or ``algo_orders``. Absent flags and the
    string ``false`` are not reduce-only. Algo rows are read through
    ``algoStatus``. This is the same classification the snapshot builder uses.
    """
    with bind_snapshot_limits(require_settings(settings)):
        facts = _parse_order(row, 0, source)
        return _classify_order(facts, (), False).kind is _Kind.PLAIN_ENTRY


def _unusable(reason: str) -> AccountSnapshotBuild:
    return AccountSnapshotBuild(reason=reason)


def _publishable_snapshot_bytes(build: object) -> bytes:
    """The writer calls this. Only bytes sealed to their digest pass."""
    if type(build) is not AccountSnapshotBuild:
        raise AccountSnapshotError("bad_type")
    body = build._body
    digest = build._digest
    if not isinstance(body, bytes) or not isinstance(digest, str):
        raise AccountSnapshotError("bad_type")
    sealed = _sealed_bytes(build._seal)
    if sealed is None or sealed != body:
        raise AccountSnapshotError("bad_type")
    if not _bytes_match_digest(body, digest):
        raise AccountSnapshotError("bad_type")
    return body


def _reread_recv(
    pair: tuple[int, int] | None,
    open_recv: int | None,
    algo_recv: int | None,
    written_at_ms: int,
) -> tuple[tuple[int, int] | None, str | None]:
    """Return the second-read receives. Missing or reversed receives are not sends."""
    if pair is None:
        if open_recv is not None or algo_recv is not None:
            return None, "bad_time"
        return None, None
    if open_recv is None or algo_recv is None:
        return None, "order_window"
    for stamp in (open_recv, algo_recv):
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0 or stamp > written_at_ms:
            return None, "bad_time"
    problem = None
    if open_recv < pair[0] or algo_recv < pair[1]:
        problem = "order_window"
    return (open_recv, algo_recv), problem


def liq_fee_rate_for(symbol: str, settings: TraderSettings) -> float:
    """Liquidation fee for one symbol at use time.

    A symbol listed in ``ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL`` uses that
    rate, including a rate below the default. Every other symbol uses
    ``ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT``.
    """
    require_settings(settings)
    rates = catalog_rate_map(settings, "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL")
    key = symbol.strip().upper()
    if key in rates:
        return float(rates[key])
    return catalog_float(settings, "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT")


def _resolve_fee(
    loaded: TraderSettings,
    opened: Sequence[_Opened],
    caller_fee: Decimal | None,
) -> tuple[Decimal, dict[str, Decimal], list[str]] | str:
    rates = catalog_rate_map(loaded, "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL")
    parsed: dict[str, Decimal] = {}
    for symbol, rate in rates.items():
        number = Decimal(str(rate))
        if not number.is_finite() or number <= 0:
            return "bad_liq_fee"
        parsed[symbol] = number
    base = (
        Decimal(str(catalog_float(loaded, "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT")))
        if caller_fee is None
        else caller_fee
    )
    if not base.is_finite() or base <= 0:
        return "bad_liq_fee"
    warnings: list[str] = []
    symbols = {position.symbol for position in opened}
    for symbol in symbols:
        if symbol not in parsed:
            warnings.append("liq_fee_estimated")
    if not symbols:
        warnings = []
    return base, parsed, warnings


def _summary_clock(
    summary: Mapping[str, object] | None,
    send: int | None,
    recv: int | None,
    written_at_ms: int,
) -> str | tuple[int, int]:
    """Bind the account-summary read. Missing stamps are ``order_window``."""
    if summary is None:
        if send is not None or recv is not None:
            return "bad_time"
        return "absent"
    if send is None or recv is None:
        return "order_window"
    for stamp in (send, recv):
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0:
            return "bad_time"
        if stamp > written_at_ms:
            return "future_time"
    if recv < send:
        return "order_window"
    return send, recv


def _wallet_figures(
    loaded: TraderSettings,
    wallet: tuple[Decimal, Decimal],
    summary: Mapping[str, object] | None,
    multi_assets: bool,
) -> tuple[Decimal, Decimal, list[str]] | str:
    wallet_amount, available_amount = wallet
    if summary is None:
        return wallet_amount, available_amount, []
    parsed = _summary_numbers(summary)
    if isinstance(parsed, str):
        return parsed
    total, upnl = parsed[0], parsed[1]
    warnings: list[str] = []
    if not multi_assets:
        tol_usdt = Decimal(str(catalog_float(loaded, "ACCOUNT_SNAPSHOT_BALANCE_TOL_USDT")))
        tol_frac = Decimal(str(catalog_float(loaded, "ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC")))
        zero = Decimal(0)
        product_width = len(tol_frac.as_tuple().digits) + len(total.as_tuple().digits)

        def _scale() -> Decimal:
            return tol_frac * abs(total)

        scaled = _exact_apply((tol_frac, total), 2, _scale, precision=product_width)

        def _over() -> bool:
            tol = tol_usdt if tol_usdt >= scaled else scaled
            room = total + (upnl if upnl > 0 else zero) + tol
            return available_amount > room

        operands = (tol_usdt, scaled, total, upnl, available_amount, zero)
        if _exact_apply(operands, len(operands), _over):
            warnings.append("balance_check_warn")
    return total, available_amount, warnings


def _summary_numbers(summary: Mapping[str, object]) -> tuple[Decimal, Decimal, Decimal] | str:
    """Read the three wallet fields. Extra response keys are ignored."""
    keys = ("totalWalletBalance", "totalUnrealizedProfit", "availableBalance")
    if not isinstance(summary, Mapping) or any(key not in summary for key in keys):
        return "bad_balance"
    numbers: list[Decimal] = []
    for key in keys:
        number = _decimal(summary.get(key))
        if number is None:
            return "bad_balance"
        numbers.append(number)
    return numbers[0], numbers[1], numbers[2]


def _orphan_warnings(judged: Sequence[tuple[_Facts, OrderClass]]) -> list[str]:
    if any(verdict.kind is _Kind.ORPHAN for _order, verdict in judged):
        return ["orphan_stop"]
    return []


def _trigger_warnings(judged: Sequence[tuple[_Facts, OrderClass]]) -> list[str]:
    if any(order.working_type == "CONTRACT_PRICE" for order, _verdict in judged):
        return ["contract_price_trigger"]
    return []


def _as_rows(raw: object) -> list[Mapping[str, object]] | str:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return "bad_type"
    rows: list[Mapping[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return "bad_type"
        rows.append(item)
    return rows


def _fetch_times(
    raw: object,
    present: Mapping[str, bool],
    written_at_ms: int,
    *,
    allow_missing: bool = False,
) -> dict[str, int] | str:
    if raw is None:
        return {} if allow_missing else "bad_time"
    if not isinstance(raw, Mapping):
        return "bad_time"
    for key in raw:
        if key not in SECTION_NAMES:
            return "bad_time"
    found: dict[str, int] = {}
    for name, flag in present.items():
        if not flag:
            continue
        if name not in raw:
            if allow_missing:
                continue
            return "bad_time"
        stamp = raw.get(name)
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0:
            return "bad_time"
        if stamp > written_at_ms:
            return "future_time"
        found[name] = stamp
    return found


def _usdt(rows: Sequence[Mapping[str, object]]) -> tuple[Decimal, Decimal] | str:
    found = [
        row
        for row in rows
        if isinstance(row.get("asset"), str) and str(row.get("asset")).strip().upper() == "USDT"
    ]
    if not found:
        return "missing_usdt"
    if len(found) > 1:
        return "duplicate_usdt"
    row = found[0]
    if "balance" not in row or "availableBalance" not in row:
        return "bad_balance"
    wallet = _decimal(row.get("balance"))
    available = _decimal(row.get("availableBalance"))
    if wallet is None or available is None or wallet < 0 or available < 0:
        return "bad_balance"
    return wallet, available


@dataclass(frozen=True, slots=True)
class _Status:
    pause_active: bool | None
    pause_reason: str | None
    x4_mode: str | None
    x4_remaining: int | None
    risk_pct: Decimal | None
    maintenance: Decimal | None
    liquidation_fee: Decimal | None
    new_margin_mode: str | None


def _caller_status(
    *,
    pause_active: bool | None,
    pause_reason: str | None,
    x4_mode: str | None,
    x4_remaining: int | None,
    risk_pct: float | None,
    maintenance_margin_rate: float | None,
    liquidation_fee_rate: float | None,
    new_margin_mode: str | None,
) -> _Status | str:
    if pause_active is not None and not isinstance(pause_active, bool):
        return "bad_status"
    if pause_reason is not None and not _pause_ok(pause_reason):
        return "bad_status"
    if x4_mode is not None and (not isinstance(x4_mode, str) or x4_mode not in {"warn", "block"}):
        return "bad_status"
    if x4_remaining is not None and (
        isinstance(x4_remaining, bool) or not isinstance(x4_remaining, int) or x4_remaining < 0
    ):
        return "bad_status"
    risk = _bounded_risk(risk_pct)
    if isinstance(risk, str):
        return risk
    maintenance = _fraction(maintenance_margin_rate, positive=True)
    if isinstance(maintenance, str):
        return "bad_status"
    if isinstance(liquidation_fee_rate, float) and not math.isfinite(liquidation_fee_rate):
        return "bad_liq_fee"
    fee = _fraction(liquidation_fee_rate, positive=False)
    if isinstance(fee, str):
        return "bad_status"
    if isinstance(fee, Decimal) and (not fee.is_finite() or fee <= 0):
        return "bad_liq_fee"
    mode = _mode_text(new_margin_mode)
    if mode == "bad":
        return "bad_status"
    return _Status(
        pause_active=pause_active,
        pause_reason=pause_reason,
        x4_mode=x4_mode,
        x4_remaining=x4_remaining,
        risk_pct=risk,
        maintenance=maintenance,
        liquidation_fee=fee,
        new_margin_mode=mode,
    )


def _pause_ok(reason: object) -> bool:
    if not isinstance(reason, str) or not reason.isascii():
        return False
    if not 1 <= len(reason) <= _limits().max_reason_len:
        return False
    return reason.replace("_", "").isalnum()


def _bounded_risk(value: object) -> Decimal | None | str:
    if value is None:
        return None
    number = _decimal(value)
    if number is None or number <= 0:
        return "risk_pct"
    spec = next(item for item in settings_catalog() if item.key == "RISK_PCT_SOURCE")
    if not Decimal(str(spec.minimum)) <= number <= Decimal(str(spec.maximum)):
        return "risk_pct"
    return number


def _fraction(value: object, *, positive: bool) -> Decimal | None | str:
    if value is None:
        return None
    number = _decimal(value)
    if number is None:
        return "bad"
    if positive and (number <= 0 or number > 1):
        return "bad"
    if not positive and number > 1:
        return "bad"
    return number


def _mode_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return "bad"
    folded = value.strip().lower()
    if folded == "crossed":
        folded = "cross"
    if folded not in {"isolated", "cross"}:
        return "bad"
    return folded


def _configs(rows: list[Mapping[str, object]] | None) -> dict[str, _Config] | str:
    if rows is None:
        return {}
    found: dict[str, _Config] = {}
    for row in rows:
        symbol = _symbol(row.get("symbol"))
        if symbol is None:
            return "bad_type"
        item = _Config(*_pair(row))
        previous = found.get(symbol)
        if previous is None:
            found[symbol] = item
            continue
        found[symbol] = _merge_config(previous, item)
    return found


def _pair(row: Mapping[str, object]) -> tuple[str, int | None, str, str | None]:
    leverage_state, leverage = _leverage_field(row)
    mode_state, mode = _mode_field(row)
    return leverage_state, leverage, mode_state, mode


def _merge_config(left: _Config, right: _Config) -> _Config:
    leverage_state, leverage = _merge_part(
        left.leverage_state, left.leverage, right.leverage_state, right.leverage
    )
    mode_state, mode = _merge_part(left.mode_state, left.mode, right.mode_state, right.mode)
    return _Config(
        leverage_state,
        leverage if isinstance(leverage, int) else None,
        mode_state,
        mode if isinstance(mode, str) else None,
    )


def _merge_part(
    left_state: str,
    left: int | str | None,
    right_state: str,
    right: int | str | None,
) -> tuple[str, int | str | None]:
    if left_state == "bad" or right_state == "bad":
        return "bad", None
    if left_state == "conflict" or right_state == "conflict":
        return "conflict", None
    if left_state == "value" and right_state == "value":
        if left != right:
            return "conflict", None
        return "value", left
    if left_state == "value":
        return "value", left
    if right_state == "value":
        return "value", right
    return "missing", None


def _leverage_field(row: Mapping[str, object]) -> tuple[str, int | None]:
    if "leverage" not in row:
        return "missing", None
    raw = row.get("leverage")
    if isinstance(raw, bool) or raw is None:
        return "bad", None
    if isinstance(raw, str):
        number = _ascii_int(text=raw.strip())
        if number is None:
            return "bad", None
    elif isinstance(raw, int):
        number = raw
    else:
        return "bad", None
    if not 1 <= number <= _limits().max_leverage:
        return "bad", None
    return "value", number


def _mode_field(row: Mapping[str, object]) -> tuple[str, str | None]:
    if "marginType" not in row:
        return "missing", None
    mode = _mode_text(row.get("marginType"))
    if mode is None or mode == "bad":
        return "bad", None
    return "value", mode


def _maintenance(
    rows: list[Mapping[str, object]] | None,
    explicit: Decimal | None,
) -> tuple[Decimal | None, str | None]:
    if rows is None:
        return explicit, None
    derived = _bracket_rate(rows)
    if derived == "bad":
        return None, "bad_brackets"
    if not isinstance(derived, Decimal):
        return explicit, None
    if explicit is None:
        return derived, None
    return max(explicit, derived), None


def _bracket_rate(rows: Sequence[Mapping[str, object]]) -> Decimal | None | str:
    if not rows:
        return None
    rates: list[Decimal] = []
    for row in rows:
        parsed = _bracket_row(row)
        if isinstance(parsed, str):
            return "bad"
        rates.extend(parsed)
    return max(rates)


def _bracket_row(row: Mapping[str, object]) -> list[Decimal] | str:
    if "brackets" in row:
        inner = row.get("brackets")
        if isinstance(inner, (str, bytes)) or not isinstance(inner, list) or not inner:
            return "bad"
        rates: list[Decimal] = []
        for item in inner:
            if not isinstance(item, Mapping) or "maintMarginRatio" not in item:
                return "bad"
            number = _decimal(item.get("maintMarginRatio"))
            if number is None or number <= 0 or number > 1:
                return "bad"
            rates.append(number)
        return rates
    if "maintMarginRatio" not in row:
        return "bad"
    number = _decimal(row.get("maintMarginRatio"))
    if number is None or number <= 0 or number > 1:
        return "bad"
    return [number]


def _open_positions(
    rows: list[Mapping[str, object]] | None,
    configs: Mapping[str, _Config],
) -> tuple[tuple[_Opened, ...], str | None]:
    if rows is None:
        return (), None
    opened: list[_Opened] = []
    for row in rows:
        parsed = _one_position(row, configs)
        if isinstance(parsed, str):
            return (), parsed
        if parsed is not None:
            opened.append(parsed)
    return tuple(opened), None


def _one_position(row: Mapping[str, object], configs: Mapping[str, _Config]) -> _Opened | str | None:
    if "positionAmt" not in row:
        return "bad_position"
    amount = _decimal(row.get("positionAmt"))
    if amount is None:
        return "bad_position"
    if amount == 0:
        return None
    symbol = _symbol(row.get("symbol"))
    if symbol is None:
        return "bad_position"
    entry = _optional_positive(row, "entryPrice")
    if not isinstance(entry, Decimal):
        return "bad_position"
    mark = _optional_positive(row, "markPrice", blank_ok=True)
    if isinstance(mark, str):
        return "bad_position"
    liquidation = _optional_positive(row, "liquidationPrice", blank_ok=True)
    if isinstance(liquidation, str):
        return "bad_position"
    position_side, side_reason = _position_side(row)
    if position_side == "bad":
        return "bad_position"
    asset, asset_reason = _margin_asset(row)
    if asset == "bad":
        return "bad_position"
    leverage, leverage_reason = _resolve_leverage(row, configs.get(symbol))
    mode, mode_reason = _resolve_mode(row, configs.get(symbol))
    isolated = _isolated_commitment(row, mode)
    if isinstance(isolated, str):
        return "bad_position"
    reasons = tuple(
        reason for reason in (side_reason, asset_reason, leverage_reason, mode_reason) if reason is not None
    )
    return _Opened(
        symbol=symbol,
        side="long" if amount > 0 else "short",
        qty=amount.copy_abs(),
        entry=entry,
        mark=mark,
        liquidation_price=liquidation,
        leverage=leverage,
        margin_mode=mode,
        isolated_margin=isolated,
        position_side=None if position_side == "missing" else position_side,
        margin_asset=None if asset == "missing" else asset,
        reasons=reasons,
    )


def _control_value(
    raw: object,
    *,
    allowed: frozenset[str] | None = None,
) -> tuple[_Control, Decimal | None]:
    """Parse one present control. Absent is decided by ``_control_field``.

    An enum is valid only when ``raw`` is one of ``allowed``. A number is
    valid when it is a finite Decimal, and numeric zero is zero. ``None``,
    a blank string, a bool, and non-numeric text are invalid.
    """
    if allowed is not None:
        if isinstance(raw, str) and raw in allowed:
            return _Control.VALID, None
        return _Control.INVALID, None
    if isinstance(raw, bool) or raw is None:
        return _Control.INVALID, None
    if isinstance(raw, str) and raw.strip() == "":
        return _Control.INVALID, None
    number = _decimal(raw)
    if number is None:
        return _Control.INVALID, None
    return _Control.VALID, number


def _control_field(
    row: Mapping[str, object],
    key: str,
    *,
    allowed: frozenset[str] | None = None,
) -> tuple[_Control, Decimal | None]:
    """One control field: absent, valid, or invalid."""
    if key not in row:
        return _Control.ABSENT, None
    return _control_value(row.get(key), allowed=allowed)


def _optional_positive(
    row: Mapping[str, object],
    key: str,
    *,
    blank_ok: bool = False,
) -> Decimal | None | str:
    state, number = _control_field(row, key)
    if state is _Control.ABSENT:
        return None if blank_ok else "missing"
    if state is _Control.INVALID:
        return "bad"
    assert number is not None
    if number < 0:
        return "bad"
    if number == 0:
        return None if blank_ok else "bad"
    return number


def _non_negative_state(row: Mapping[str, object], key: str) -> tuple[str, Decimal | None]:
    if key not in row or _blank(row.get(key)):
        return "missing", None
    number = _decimal(row.get(key))
    if number is None or number < 0:
        return "bad", None
    return "value", number


def _isolated_commitment(row: Mapping[str, object], mode: str | None) -> Decimal | None | str:
    """Value stored in ``AccountPosition.isolated_margin``.

    S3 reserves the larger of ``qty * entry / leverage`` and this field for
    an isolated position, and ignores the field on a cross position. This
    builder therefore stores the conservative isolated collateral here:
    verified ``isolatedWallet`` (wallet collateral, unrealized PnL
    excluded). When ``isolatedMargin`` is also present and valid, the
    stored figure is the larger of the two. A missing or invalid wallet
    stores ``None``, which S3 treats as unknown risk. A present
    ``isolatedMargin`` that is not a non-negative decimal is ``bad`` and
    publishes nothing. Cross and unresolved modes keep parsed
    ``isolatedMargin`` only.
    """
    margin_state, margin = _non_negative_state(row, "isolatedMargin")
    if margin_state == "bad":
        return "bad"
    if mode != "isolated":
        return margin
    wallet_state, wallet = _non_negative_state(row, "isolatedWallet")
    if wallet_state != "value":
        return None
    wallet = cast(Decimal, wallet)
    if margin is None:
        return wallet
    if _cmp(wallet, margin) >= 0:
        return wallet
    return margin


def _position_side(row: Mapping[str, object]) -> tuple[str, str | None]:
    if "positionSide" not in row or _blank(row.get("positionSide")):
        return "missing", "missing_position_side"
    raw = row.get("positionSide")
    if not isinstance(raw, str):
        return "bad", None
    side = raw.strip().upper()
    if side not in {"BOTH", "LONG", "SHORT"}:
        return "bad", None
    if side != "BOTH":
        return side, "hedge_mode"
    return side, None


def _margin_asset(row: Mapping[str, object]) -> tuple[str, str | None]:
    if "marginAsset" not in row or _blank(row.get("marginAsset")):
        return "missing", "missing_margin_asset"
    raw = row.get("marginAsset")
    if not isinstance(raw, str):
        return "bad", None
    asset = _symbol(raw)
    if asset is None:
        return "bad", None
    if asset != "USDT":
        return asset, "non_usdt_margin"
    return asset, None


def _resolve_leverage(row: Mapping[str, object], config: _Config | None) -> tuple[int | None, str | None]:
    state, value = _leverage_field(row)
    resolved, reason = _resolve(
        state,
        value,
        None if config is None else config.leverage_state,
        None if config is None else config.leverage,
        "bad_leverage",
        "leverage_conflict",
    )
    return (resolved if isinstance(resolved, int) else None), reason


def _resolve_mode(row: Mapping[str, object], config: _Config | None) -> tuple[str | None, str | None]:
    state, value = _mode_field(row)
    resolved, reason = _resolve(
        state,
        value,
        None if config is None else config.mode_state,
        None if config is None else config.mode,
        "bad_margin_mode",
        "margin_mode_conflict",
    )
    return (resolved if isinstance(resolved, str) else None), reason


def _resolve(
    explicit_state: str,
    explicit: int | str | None,
    config_state: str | None,
    config: int | str | None,
    bad_reason: str,
    conflict_reason: str,
) -> tuple[int | str | None, str | None]:
    if explicit_state == "bad" or config_state in {"bad", "conflict"}:
        if explicit_state == "bad" or config_state == "bad":
            return None, bad_reason
        return None, conflict_reason
    if explicit_state == "value" and config_state == "value" and explicit != config:
        return None, conflict_reason
    if explicit_state == "value":
        return explicit, None
    if config_state == "value":
        return config, None
    return None, None


def _field_pair(source: str, kind: str) -> tuple[str, str]:
    if source == "algo_orders":
        pairs = {
            "status": ("algoStatus", "status"),
            "type": ("orderType", "type"),
            "qty": ("quantity", "origQty"),
            "trigger": ("triggerPrice", "stopPrice"),
        }
    else:
        pairs = {
            "status": ("status", "algoStatus"),
            "type": ("type", "orderType"),
            "qty": ("origQty", "quantity"),
            "trigger": ("stopPrice", "triggerPrice"),
        }
    return pairs[kind]


def _read_pair(
    row: Mapping[str, object],
    primary: str,
    secondary: str,
    parse: Callable[[object], tuple[str, _T | None]],
) -> tuple[str, _T | None]:
    """Read one endpoint field. Both aliases must agree when both are present."""
    left_in = primary in row
    right_in = secondary in row
    if not left_in and not right_in:
        return "absent", None
    if left_in and right_in:
        left_kind, left_val = parse(row.get(primary))
        right_kind, right_val = parse(row.get(secondary))
        if left_kind == "bad" or right_kind == "bad":
            return "bad", None
        if left_kind != right_kind or left_val != right_val:
            return "conflict", None
        if left_kind != "value":
            return "none", None
        return "value", left_val
    kind, val = parse(row.get(primary if left_in else secondary))
    if kind == "bad":
        return "bad", None
    if kind != "value":
        return "none", None
    return "value", val


def _token(raw: object) -> tuple[str, str | None]:
    if not isinstance(raw, str):
        return "bad", None
    text = raw.strip().upper()
    if text == "":
        return "none", None
    return "value", text


def _qty_token(raw: object) -> tuple[str, Decimal | None]:
    if _blank(raw):
        return "bad", None
    number = _decimal(raw)
    if number is None or number < 0:
        return "bad", None
    return "value", number


def _price_token(raw: object) -> tuple[str, Decimal | None]:
    state, number = _control_value(raw)
    if state is _Control.INVALID:
        return "bad", None
    assert number is not None
    if number < 0:
        return "bad", None
    if number == 0:
        return "none", None
    return "value", number


def _book_side(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    side = value.strip().upper()
    if side in {"BUY", "SELL"}:
        return side
    return None


def _order_position_side(row: Mapping[str, object]) -> tuple[str, str | None]:
    if "positionSide" not in row:
        return "absent", None
    raw = row.get("positionSide")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "bad", None
    if not isinstance(raw, str):
        return "bad", None
    side = raw.strip().upper()
    if side not in {"BOTH", "LONG", "SHORT"}:
        return "bad", None
    return "present", side


def _working_type(row: Mapping[str, object]) -> str:
    if "workingType" not in row:
        return "absent"
    raw = row.get("workingType")
    if not isinstance(raw, str) or not raw.strip():
        return "bad"
    token = raw.strip().upper()
    if token in {"MARK_PRICE", "CONTRACT_PRICE"}:
        return token
    return "bad"


def _activated(row: Mapping[str, object]) -> str:
    if "activated" not in row:
        return "absent"
    raw = row.get("activated")
    if raw is True or (isinstance(raw, str) and raw.strip().lower() == "true"):
        return "yes"
    if raw is False or (isinstance(raw, str) and raw.strip().lower() == "false"):
        return "no"
    return "bad"


def _identity(row: Mapping[str, object], source: str) -> str | None:
    key = "algoId" if source == "algo_orders" else "orderId"
    if key not in row:
        return None
    raw = row.get(key)
    if isinstance(raw, bool) or raw is None:
        return None
    number: int
    text: str | None = None
    if isinstance(raw, int):
        number = raw
    elif isinstance(raw, str):
        text = raw.strip()
        parsed = _ascii_int(text)
        if parsed is None:
            return None
        number = parsed
    else:
        return None
    if number <= 0:
        return None
    if text is not None and text != str(number):
        return None
    return str(number)


def _named_price(row: Mapping[str, object], keys: tuple[str, ...]) -> tuple[str, Decimal | None]:
    saw_bad = False
    for key in keys:
        if key not in row:
            continue
        state, number = _control_field(row, key)
        if state is _Control.INVALID:
            saw_bad = True
            continue
        assert number is not None
        if number < 0:
            saw_bad = True
            continue
        if number == 0:
            continue
        return "value", number
    if saw_bad:
        return "bad", None
    return "none", None


def _price_protect_token(row: Mapping[str, object]) -> str:
    """Parse ``priceProtect`` on one regular or algo row.

    Both books use this name. ``jarvise_assist`` does not read or send a
    second name, so there is no alias pair. Absent, bool ``False``, and the
    exact strings ``false`` and ``FALSE`` are unprotected. Bool ``True`` and
    a string whose casefold is ``true`` are protected. Any other present
    value is malformed. The token is for classification and duplicate
    identity. It is not written into the snapshot.
    """
    if "priceProtect" not in row:
        return "off"
    raw = row.get("priceProtect")
    if raw is False:
        return "off"
    if raw is True:
        return "on"
    if isinstance(raw, str):
        if raw in {"false", "FALSE"}:
            return "off"
        if raw.casefold() == "true":
            return "on"
        return "bad:" + raw
    return "bad:" + type(raw).__name__ + ":" + repr(raw)


def _flag(row: Mapping[str, object], key: str) -> _Flag:
    """Parse ``closePosition`` or ``reduceOnly`` as absent, valid, or invalid.

    ``jarvise_assist`` accepts JSON bools and the strings ``true`` and
    ``false`` (``execute.py`` sends ``reduceOnly`` as the string ``true``;
    ``order_lines.close_position_flag`` and ``futures._close_position_true``
    treat a true string as true). Case-insensitive ``true`` / ``false`` are
    valid here. They are not stripped. ``1``, blanks, ``None``, numbers,
    and any other present value are invalid, not false.
    """
    if key not in row:
        return _Flag.ABSENT
    raw = row.get(key)
    if raw is True:
        return _Flag.TRUE
    if raw is False:
        return _Flag.FALSE
    if isinstance(raw, str):
        token = raw.casefold()
        if token == "true":
            return _Flag.TRUE
        if token == "false":
            return _Flag.FALSE
    return _Flag.INVALID


def _on(flag: _Flag) -> bool:
    return flag is _Flag.TRUE


def _off(flag: _Flag) -> bool:
    return flag is _Flag.ABSENT or flag is _Flag.FALSE


def _parse_orders(
    open_rows: list[Mapping[str, object]] | None,
    algo_rows: list[Mapping[str, object]] | None,
    times: Mapping[str, int],
) -> tuple[_Facts, ...]:
    found: list[_Facts] = []
    for source, rows in (("open_orders", open_rows), ("algo_orders", algo_rows)):
        if rows is None:
            continue
        for row in rows:
            found.append(_parse_order(row, times[source], source))
    return tuple(found)


def _parse_order(row: Mapping[str, object], seen_ms: int, source: str) -> _Facts:
    symbol, symbol_bad = _optional_symbol(row)
    book_side, side_bad = _optional_book_side(row)
    side_state, position_side = _order_position_side(row)
    status_state, status = _read_pair(row, *_field_pair(source, "status"), _token)
    type_state, otype = _read_pair(row, *_field_pair(source, "type"), _token)
    qty_state, orig = _read_pair(row, *_field_pair(source, "qty"), _qty_token)
    executed_state, executed = _executed_state(row)
    trigger_state, trigger = _read_pair(row, *_field_pair(source, "trigger"), _price_token)
    entry_state, entry_price = _named_price(row, ("price",))
    alias = status_state == "conflict" or type_state == "conflict" or qty_state == "conflict"
    alias = alias or trigger_state == "conflict"
    shape_bad = symbol_bad or side_bad or side_state == "bad"
    shape_bad = shape_bad or status_state == "bad" or type_state == "bad" or qty_state == "bad"
    shape_bad = shape_bad or executed_state == "bad" or trigger_state == "bad" or entry_state == "bad"
    stored_qty = qty_state
    if (
        qty_state == "value"
        and orig is not None
        and executed_state in {"zero", "positive"}
        and executed is not None
        and executed > orig
    ):
        stored_qty = "over"
    elif qty_state == "value":
        stored_qty = "ok"
    elif qty_state == "conflict":
        stored_qty = "conflict"
        orig = None
    elif qty_state == "bad":
        stored_qty = "bad"
        orig = None
    else:
        stored_qty = "missing"
        orig = None
    if trigger_state != "value":
        trigger = None
    if entry_state != "value":
        entry_price = None
    if executed_state == "bad":
        executed = None
    parsed_type = otype if type_state == "value" and isinstance(otype, str) else None
    reduce_only = _flag(row, "reduceOnly")
    close_position = _flag(row, "closePosition")
    if reduce_only is _Flag.INVALID or close_position is _Flag.INVALID:
        shape_bad = True
    if reduce_only is _Flag.TRUE and close_position is _Flag.TRUE:
        shape_bad = True
    if _extra_shape(row, source, parsed_type):
        shape_bad = True
    return _Facts(
        symbol=symbol,
        book_side=book_side,
        otype=parsed_type,
        reduce_only=reduce_only,
        close_position=close_position,
        position_side=position_side,
        position_side_present=side_state == "present",
        orig=orig,
        executed=executed,
        executed_state=executed_state,
        qty_state=stored_qty,
        trigger=trigger,
        trigger_state="value" if trigger_state == "value" else trigger_state,
        entry_price=entry_price,
        entry_state="value" if entry_state == "value" else entry_state,
        seen_ms=seen_ms,
        source=source,
        identity=_identity(row, source),
        status=status if status_state == "value" and isinstance(status, str) else None,
        status_state=status_state,
        type_state=type_state,
        alias_conflict=alias,
        conflict=False,
        shape_bad=shape_bad,
        price_protect=_price_protect_token(row),
        working_type=_working_type(row),
        activated=_activated(row),
    )


def _optional_symbol(row: Mapping[str, object]) -> tuple[str | None, bool]:
    if "symbol" not in row:
        return None, False
    symbol = _symbol(row.get("symbol"))
    return symbol, symbol is None


def _optional_book_side(row: Mapping[str, object]) -> tuple[str | None, bool]:
    if "side" not in row:
        return None, False
    side = _book_side(row.get("side"))
    return side, side is None


def _executed_state(row: Mapping[str, object]) -> tuple[str, Decimal | None]:
    """Absent, exact zero, one positive amount, or unusable.

    A missing key is absent. A present key must be a finite number at or
    above zero. Blank text, ``None``, and booleans are unusable, not zero.
    When both execution fields are present, both must parse and agree.
    """
    found: list[Decimal] = []
    for key in _EXECUTED_KEYS:
        if key not in row:
            continue
        kind, number = _executed_number(row.get(key))
        if kind == "bad" or number is None:
            return "bad", None
        found.append(number)
    if not found:
        return "absent", None
    if any(number != found[0] for number in found):
        return "bad", None
    if found[0] == 0:
        return "zero", Decimal(0)
    return "positive", found[0]


def _executed_number(raw: object) -> tuple[str, Decimal | None]:
    """Parse one present execution field. Blank and booleans are not zero."""
    number = _decimal(raw)
    if number is None or number < 0:
        return "bad", None
    if number == 0:
        return "zero", Decimal(0)
    return "positive", number


def _terminal_set(source: str) -> frozenset[str]:
    if source == "algo_orders":
        return _TERMINAL_ALGO
    return _TERMINAL_REGULAR


def _is_terminal(row: _Facts) -> bool:
    if row.shape_bad or row.status_state != "value":
        return False
    return row.status in _terminal_set(row.source)


def _allow_hit(row: _Facts) -> _Allow | None:
    if row.shape_bad or row.alias_conflict or row.conflict:
        return None
    if row.status_state != "value" or row.type_state != "value":
        return None
    for rule in _ALLOW:
        if row.source != rule.source or row.otype != rule.otype or row.status not in rule.statuses:
            continue
        if rule.role in {"protective", "take_profit"} and (_on(row.reduce_only) or _on(row.close_position)):
            return rule
        if rule.role == "entry" and _off(row.reduce_only) and _off(row.close_position):
            return rule
    return None


def _judge(
    orders: Sequence[_Facts],
    book: Sequence[_Opened],
    hedge: bool,
) -> tuple[tuple[_Facts, OrderClass], ...]:
    return tuple((row, _classify_order(row, book, hedge)) for row in orders)


def _unknown_reason_list(judged: Sequence[tuple[_Facts, OrderClass]]) -> list[str]:
    reasons: list[str] = []
    for _row, verdict in judged:
        if verdict.kind is _Kind.UNKNOWN:
            reasons.extend(verdict.reasons)
    return reasons


def _classify_order(row: _Facts, book: Sequence[_Opened], hedge: bool) -> OrderClass:
    """Classify one reconciled row. Unlisted shapes are unknown."""
    looking = _looks_protective(row, book)
    if row.alias_conflict:
        return _unknown(("conflicting_alias",), looking)
    if row.conflict:
        return _unknown(("conflicting_order",), looking)
    if row.price_protect != "off":
        return _unknown(("unknown_order_shape",), looking)
    if row.working_type == "bad":
        if row.otype == "TAKE_PROFIT_MARKET":
            return _unknown(("unknown_order_shape",), looking)
        return _unknown(("unknown_stop_trigger",), looking)
    if row.executed_state == "bad":
        return _unknown(("unknown_order_qty",), looking)
    if _is_terminal(row):
        return OrderClass(_Kind.TERMINAL, (), None, False, False)
    hit = _allow_hit(row)
    if hit is None:
        return _unknown(_unknown_reasons(row), looking)
    if hit.role == "protective":
        return _protective_class(row, book, hedge)
    if hit.role == "take_profit":
        return _take_profit_class(row, book)
    return _entry_class(row)


def _unknown(reasons: tuple[str, ...], looking: bool) -> OrderClass:
    return OrderClass(_Kind.UNKNOWN, reasons, None, False, looking)


def _unknown_reasons(row: _Facts) -> tuple[str, ...]:
    reasons: list[str] = []
    if row.otype in {"STOP", "TRAILING_STOP_MARKET"}:
        reasons.append("unverified_stop_type")
    if row.status == "TRIGGERED":
        reasons.append("unknown_order_state")
        reasons.append("unknown_order_qty")
    elif row.status_state == "bad":
        reasons.append("unknown_order_shape")
    elif row.status_state != "value" or (
        row.status not in _ACTIVE_STATUSES and row.status not in _terminal_set(row.source)
    ):
        reasons.append("unknown_order_state")
    if _on(row.close_position) and row.otype != "STOP_MARKET":
        reasons.append("unknown_order_shape")
    if row.otype in _ENTRY_TYPES and (_on(row.reduce_only) or _on(row.close_position)):
        reasons.append("unknown_order_shape")
    if row.qty_state in {"missing", "over"} or (
        row.executed_state == "positive" and row.source == "algo_orders"
    ):
        reasons.append("unknown_order_qty")
    if row.qty_state == "bad" or row.shape_bad:
        reasons.append("unknown_order_shape")
    if (
        row.otype == "STOP_MARKET"
        and (_on(row.reduce_only) or _on(row.close_position))
        and row.trigger_state != "value"
    ):
        reasons.append("unknown_stop_trigger")
    if row.identity is None and not _is_terminal(row):
        reasons.append("missing_order_identity")
    if not reasons:
        reasons.append("unknown_order_shape")
    return tuple(dict.fromkeys(reasons))


def _trailing_qualifies(row: _Facts, book: Sequence[_Opened]) -> bool:
    """A trailing stop counts only when activation and the live trigger are proven."""
    if row.activated != "yes" or row.trigger is None:
        return False
    matches = [position for position in book if _closes(row, position)]
    if len(matches) != 1:
        return False
    position = matches[0]
    trigger = row.trigger
    if position.side == "long":
        if trigger >= position.entry:
            return False
        if position.mark is not None and trigger >= position.mark:
            return False
        if position.liquidation_price is not None and trigger <= position.liquidation_price:
            return False
        return True
    if trigger <= position.entry:
        return False
    if position.mark is not None and trigger <= position.mark:
        return False
    if position.liquidation_price is not None and trigger >= position.liquidation_price:
        return False
    return True


def _hedge_book(book: Sequence[_Opened]) -> bool:
    return any(position.position_side in {"LONG", "SHORT"} for position in book)


def _mode_hedge(dual_side_position: bool | None, book: Sequence[_Opened]) -> bool:
    """Hedge mode from the account flag, or from open positions when it is unknown.

    ``None`` keeps the old inference. A flat book then rejects a ``LONG`` or
    ``SHORT`` order, which is fail-closed. ``True`` is hedge even with no
    open position. ``False`` is one-way.
    """
    if dual_side_position is True:
        return True
    if dual_side_position is False:
        return False
    return _hedge_book(book)


def _position_mode_fits(row: _Facts, hedge: bool) -> bool:
    """True when ``positionSide`` belongs to the account's position mode."""
    if not row.position_side_present:
        return True
    if hedge:
        return row.position_side in {"LONG", "SHORT"}
    return row.position_side == "BOTH"


def _orphan_malformed(row: _Facts, book: Sequence[_Opened], hedge: bool) -> bool:
    """A leftover row that stays unknown, the same as before the orphan rule.

    A real stop needs a side, a working quantity unless it closes the whole
    position, and a ``positionSide`` the account mode accepts.
    """
    if row.book_side is None:
        return True
    if not _on(row.close_position) and _remaining_of(row) <= 0:
        return True
    return not _position_mode_fits(row, hedge)


def _protective_class(row: _Facts, book: Sequence[_Opened], hedge: bool) -> OrderClass:
    looking = _looks_protective(row, book)
    problem = _quantity_reason(row)
    if problem is not None:
        return _unknown((problem,), looking)
    if row.trigger_state != "value":
        return _unknown(("unknown_stop_trigger",), looking)
    if row.identity is None:
        return _unknown(("missing_order_identity",), looking)
    if row.otype == "TRAILING_STOP_MARKET" and not _trailing_qualifies(row, book):
        return _unknown(("unverified_stop_type",), looking)
    whole = _on(row.close_position)
    if not any(_closes(row, position) for position in book):
        if row.symbol is not None and all(position.symbol != row.symbol for position in book):
            if _orphan_malformed(row, book, hedge):
                return _unknown(("unknown_order_shape",), looking)
            return OrderClass(_Kind.ORPHAN, (), _remaining_of(row), whole, False)
        return _unknown(("unknown_order_shape",), looking)
    if whole and _close_all_exhausted(row):
        return _unknown(("unknown_order_qty",), looking)
    kind = _Kind.PROTECTIVE_ALGO if row.source == "algo_orders" else _Kind.PROTECTIVE_REGULAR
    return OrderClass(kind, (), _remaining_of(row), whole, False)


def _take_profit_class(row: _Facts, book: Sequence[_Opened]) -> OrderClass:
    """A closing reduce-only or close-all take-profit. It is not cover and not an entry."""
    if row.working_type not in {"MARK_PRICE", "CONTRACT_PRICE"}:
        return _unknown(("unknown_order_shape",), False)
    if _quantity_reason(row) is not None or row.trigger_state != "value" or row.identity is None:
        return _unknown(("unknown_order_shape",), False)
    if not _on(row.close_position) and _remaining_of(row) <= 0:
        return _unknown(("unknown_order_shape",), False)
    if row.symbol is None or not any(_closes(row, position) for position in book):
        return _unknown(("unknown_order_shape",), False)
    return OrderClass(_Kind.TAKE_PROFIT, (), _remaining_of(row), _on(row.close_position), False)


def _entry_class(row: _Facts) -> OrderClass:
    problem = _quantity_reason(row)
    if problem is not None:
        return _unknown((problem,), False)
    if row.symbol is None or row.book_side is None or row.entry_price is None:
        return _unknown(("unknown_order_shape",), False)
    if row.identity is None:
        return _unknown(("missing_order_identity",), False)
    remaining = _remaining_of(row)
    if remaining <= 0:
        return _unknown(("unknown_order_qty",), False)
    return OrderClass(_Kind.PLAIN_ENTRY, (), remaining, False, False)


def _quantity_reason(row: _Facts) -> str | None:
    if row.qty_state != "ok":
        return "unknown_order_qty"
    if row.source == "algo_orders":
        return _algo_quantity_reason(row)
    return _regular_quantity_reason(row)


def _algo_quantity_reason(row: _Facts) -> str | None:
    if row.status == "PARTIALLY_FILLED":
        if row.executed_state != "positive":
            return "unknown_order_qty"
        return None
    if row.executed_state not in {"absent", "zero"}:
        return "unknown_order_qty"
    return None


def _regular_quantity_reason(row: _Facts) -> str | None:
    if row.executed_state not in {"zero", "positive"}:
        return "unknown_order_qty"
    executed = cast(Decimal, row.executed)
    if row.status == "NEW" and executed != 0:
        return "unknown_order_qty"
    if row.status == "PARTIALLY_FILLED" and executed == 0:
        return "unknown_order_qty"
    return None


def _remaining_of(row: _Facts) -> Decimal:
    orig = cast(Decimal, row.orig)
    if row.source == "algo_orders" and row.executed_state in {"absent", "zero"}:
        return orig
    return _exact_sub(orig, cast(Decimal, row.executed))


def _close_all_exhausted(row: _Facts) -> bool:
    """True when a close-all row does not still have working quantity.

    The whole-position rule needs ``NEW`` with executed quantity 0, or
    ``PARTIALLY_FILLED`` with ``0 < executedQty < origQty``. ``NEW`` is
    already rejected by the quantity checks unless executed quantity is 0
    (regular) or absent/zero (algo). A partial fill that has executed the
    original quantity, or more, is not cover.
    """
    if row.status != "PARTIALLY_FILLED":
        return False
    executed = cast(Decimal, row.executed)
    orig = cast(Decimal, row.orig)
    return _cmp(executed, orig) >= 0


def _looks_protective(row: _Facts, book: Sequence[_Opened]) -> bool:
    if row.symbol is None or not any(position.symbol == row.symbol for position in book):
        return False
    if row.close_position is _Flag.TRUE or row.close_position is _Flag.INVALID:
        return True
    return row.otype in _STOP_LIKE


def _closes(row: _Facts, position: _Opened) -> bool:
    if row.symbol != position.symbol or row.book_side is None:
        return False
    closing = "SELL" if position.side == "long" else "BUY"
    if row.book_side != closing:
        return False
    if not row.position_side_present:
        return True
    expected = position.position_side if position.position_side is not None else "BOTH"
    return row.position_side == expected


def _settle_orders(orders: Sequence[_Facts]) -> tuple[_Facts, ...]:
    """Group by identity before any terminal row is dropped."""
    grouped: dict[tuple[str, str], list[_Facts]] = {}
    loose: list[_Facts] = []
    for order in orders:
        if order.identity is None:
            loose.append(order)
            continue
        grouped.setdefault((order.source, order.identity), []).append(order)
    kept = list(loose)
    for group in grouped.values():
        if all(_same_facts(group[0], other) for other in group[1:]):
            kept.append(group[0])
            continue
        kept.append(
            replace(
                group[0],
                conflict=True,
                close_position=_Flag.FALSE,
                orig=None,
                executed=None,
                qty_state="missing",
                trigger=None,
                trigger_state="missing",
                entry_price=None,
                entry_state="missing",
            )
        )
    return tuple(kept)


def _same_facts(left: _Facts, right: _Facts) -> bool:
    return (
        left.symbol == right.symbol
        and left.book_side == right.book_side
        and left.otype == right.otype
        and left.reduce_only == right.reduce_only
        and left.close_position == right.close_position
        and left.position_side == right.position_side
        and left.position_side_present == right.position_side_present
        and left.orig == right.orig
        and left.executed == right.executed
        and left.executed_state == right.executed_state
        and left.qty_state == right.qty_state
        and left.trigger == right.trigger
        and left.trigger_state == right.trigger_state
        and left.entry_price == right.entry_price
        and left.entry_state == right.entry_state
        and left.source == right.source
        and left.status == right.status
        and left.status_state == right.status_state
        and left.type_state == right.type_state
        and left.alias_conflict == right.alias_conflict
        and left.shape_bad == right.shape_bad
        and left.price_protect == right.price_protect
        and left.working_type == right.working_type
        and left.activated == right.activated
    )


@dataclass(frozen=True, slots=True)
class _Reread:
    orders: tuple[_Facts, ...]
    open_ms: int
    algo_ms: int


def _sandwich(
    open_rows: Sequence[Mapping[str, object]] | None,
    algo_rows: Sequence[Mapping[str, object]] | None,
    open_ms: int | None,
    algo_ms: int | None,
    written_at_ms: int,
    cap: int,
) -> _Reread | None | str:
    """Parse the optional second order read. ``None`` means it was not supplied."""
    pieces = (open_rows, algo_rows, open_ms, algo_ms)
    if all(piece is None for piece in pieces):
        return None
    if any(piece is None for piece in pieces):
        return "bad_time"
    open_clock = _after_clock(open_ms, written_at_ms)
    if isinstance(open_clock, str):
        return open_clock
    algo_clock = _after_clock(algo_ms, written_at_ms)
    if isinstance(algo_clock, str):
        return algo_clock
    opened = _as_rows(open_rows)
    if isinstance(opened, str):
        return opened
    algos = _as_rows(algo_rows)
    if isinstance(algos, str):
        return algos
    if len(opened) > cap or len(algos) > cap:
        return "too_many_rows"
    parsed = _parse_orders(
        opened,
        algos,
        {"open_orders": open_clock, "algo_orders": algo_clock},
    )
    return _Reread(_settle_orders(parsed), open_clock, algo_clock)


def _after_clock(stamp: object, written_at_ms: int) -> int | str:
    if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0:
        return "bad_time"
    if stamp > written_at_ms:
        return "future_time"
    return stamp


def _orders_same(left: Sequence[_Facts], right: Sequence[_Facts]) -> bool:
    return _working_keys(left) == _working_keys(right)


def _working_keys(rows: Sequence[_Facts]) -> tuple[tuple[object, ...], ...]:
    keys = [key for row in rows if (key := _working_key(row)) is not None]
    return tuple(sorted(keys, key=repr))


def _unknown_terminal(row: _Facts) -> bool:
    """True when a terminal status must not hide the row.

    Conflicts, alias conflicts, and any other unknown token (here an
    unknown ``priceProtect``) stay in the working-order comparison.
    """
    return row.conflict or row.alias_conflict or row.price_protect != "off"


def _working_key(row: _Facts) -> tuple[object, ...] | None:
    """Identity plus parsed state and quantity.

    A clean terminal row is not working. An unknown row is kept even when
    its status text is terminal.
    """
    if _is_terminal(row) and not _unknown_terminal(row):
        return None
    return (
        row.source,
        row.identity,
        row.symbol,
        row.book_side,
        row.otype,
        row.status,
        row.status_state,
        row.qty_state,
        None if row.orig is None else _text(row.orig),
        row.executed_state,
        None if row.executed is None else _text(row.executed),
        row.reduce_only.value,
        row.close_position.value,
        row.trigger_state,
        None if row.trigger is None else _text(row.trigger),
        row.entry_state,
        None if row.entry_price is None else _text(row.entry_price),
        row.price_protect,
        row.shape_bad,
        row.alias_conflict,
        row.conflict,
        row.type_state,
        row.position_side,
        row.position_side_present,
        row.working_type,
        row.activated,
    )


def _crossed_symbols(
    judged: Sequence[tuple[_Facts, OrderClass]],
    book: Sequence[_Opened],
) -> frozenset[str]:
    """Symbols with protective-looking rows in both order books."""
    books: dict[str, set[str]] = {}
    for order, verdict in judged:
        if order.symbol is None or verdict.kind is _Kind.TERMINAL:
            continue
        if not _looks_protective(order, book):
            continue
        books.setdefault(order.symbol, set()).add(order.source)
    return frozenset(
        symbol for symbol, sources in books.items() if "open_orders" in sources and "algo_orders" in sources
    )


_TRAILING_KEYS = ("activatePrice", "callbackRate", "priceRate")


def _extra_shape(row: Mapping[str, object], source: str, otype: str | None) -> bool:
    """True when a present field makes the row an unknown shape."""
    tif, _ignored = _control_field(row, "timeInForce", allowed=_TIME_IN_FORCE_OK)
    if tif is _Control.INVALID or _numeric_control_blocks(row, "goodTillDate"):
        return True
    if otype in _STOP_LIKE | {"TAKE_PROFIT_MARKET"} and any(
        _numeric_control_blocks(row, key) for key in _TRAILING_KEYS
    ):
        return True
    if source == "algo_orders" and otype in _STOP_LIKE | {"TAKE_PROFIT_MARKET"}:
        return _algo_type_rejected(row)
    return False


def _numeric_control_blocks(row: Mapping[str, object], key: str) -> bool:
    """True when a present number is invalid or not zero."""
    state, number = _control_field(row, key)
    if state is _Control.ABSENT:
        return False
    if state is _Control.INVALID:
        return True
    assert number is not None
    return number != 0


def _algo_type_rejected(row: Mapping[str, object]) -> bool:
    """Algo stops and take-profits need the exact string ``CONDITIONAL``.

    A missing key, padding, and a different case are all unknown. There is
    no trim and no case fold.
    """
    return row.get("algoType") != "CONDITIONAL"


def _coverage(
    position: _Opened,
    judged: Sequence[tuple[_Facts, OrderClass]],
    crossed: frozenset[str],
) -> _Cover:
    """Select the tightest stop that covers the position by itself.

    A partial stop does not lend its quantity, or a close-all flag, to a
    different trigger. With no such stop the book is ``stop_partial_qty``.
    """
    empty = _Cover(None, None, False, (), ())
    blocked = position.symbol in crossed or any(
        verdict.kind is _Kind.UNKNOWN and verdict.protective_looking and order.symbol == position.symbol
        for order, verdict in judged
    )
    if blocked:
        return empty
    matched = [
        (order, verdict)
        for order, verdict in judged
        if verdict.kind in {_Kind.PROTECTIVE_ALGO, _Kind.PROTECTIVE_REGULAR} and _closes(order, position)
    ]
    if not matched:
        return empty
    qualifying: list[tuple[_Facts, OrderClass, Decimal]] = []
    partials: list[tuple[_Facts, OrderClass, Decimal]] = []
    for order, verdict in matched:
        remaining = verdict.remaining if verdict.remaining is not None else Decimal(0)
        if verdict.close_position or _cmp(remaining, position.qty) >= 0:
            qualifying.append((order, verdict, remaining))
        else:
            partials.append((order, verdict, remaining))
    pool = qualifying if qualifying else partials
    order, verdict, remaining = _pick_cover(position.side, pool)
    stop = cast(Decimal, order.trigger)
    reasons = list(_stop_notes(position, stop))
    guards = tuple(
        sorted(
            (_guard_row(row, row_verdict) for row, row_verdict in matched),
            key=lambda item: (str(item["price"]), str(item["qty"]), bool(item["close_position"])),
        )
    )
    if not qualifying:
        reasons.append("stop_partial_qty")
        return _Cover(stop, remaining, False, tuple(reasons), guards)
    stop_qty = position.qty if verdict.close_position else remaining
    return _Cover(stop, stop_qty, bool(verdict.close_position), tuple(reasons), guards)


def _pick_cover(
    side: str,
    rows: Sequence[tuple[_Facts, OrderClass, Decimal]],
) -> tuple[_Facts, OrderClass, Decimal]:
    def _price(item: tuple[_Facts, OrderClass, Decimal]) -> Decimal:
        return cast(Decimal, item[0].trigger)

    if side == "long":
        return max(rows, key=_price)
    return min(rows, key=_price)


def _stop_notes(position: _Opened, stop: Decimal) -> tuple[str, ...]:
    reasons: list[str] = []
    if position.mark is not None:
        through = stop >= position.mark if position.side == "long" else stop <= position.mark
        if through:
            reasons.append("stop_through_mark")
    if position.liquidation_price is not None:
        beyond = (
            stop <= position.liquidation_price
            if position.side == "long"
            else stop >= position.liquidation_price
        )
        if beyond:
            reasons.append("stop_beyond_liquidation")
    return tuple(reasons)


def _guard_row(order: _Facts, verdict: OrderClass) -> dict[str, object]:
    remaining = verdict.remaining if verdict.remaining is not None else Decimal(0)
    return {
        "close_position": bool(verdict.close_position),
        "price": _text(cast(Decimal, order.trigger)),
        "qty": _text(remaining),
    }


def _pending(
    judged: Sequence[tuple[_Facts, OrderClass]],
    configs: Mapping[str, _Config],
) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []
    for order, verdict in judged:
        if verdict.kind is not _Kind.PLAIN_ENTRY:
            continue
        symbol = cast(str, order.symbol)
        entry = cast(Decimal, order.entry_price)
        remaining = cast(Decimal, verdict.remaining)
        leverage = _config_leverage(configs.get(symbol))
        reserved = None if leverage is None else _reserved_margin(remaining, entry, leverage)
        rows.append(
            {
                "entry": _text(entry),
                "last_seen_ms": order.seen_ms,
                "leverage": leverage,
                "qty": _text(remaining),
                "reserved_margin_usdt": None if reserved is None else _text(reserved),
                "side": "long" if order.book_side == "BUY" else "short",
                "source": order.source,
                "symbol": symbol,
            }
        )
    return tuple(rows)


def _config_leverage(config: _Config | None) -> int | None:
    if config is None or config.leverage_state != "value":
        return None
    return config.leverage


def _position_dict(
    position: _Opened,
    coverage: _Cover,
    seen_ms: int,
    fee: Decimal,
) -> dict[str, object]:
    stop, stop_qty, close_position = coverage.stop, coverage.stop_qty, coverage.close_position
    return {
        "close_position": close_position,
        "entry": _text(position.entry),
        "isolated_margin": None if position.isolated_margin is None else _text(position.isolated_margin),
        "last_seen_ms": seen_ms,
        "leverage": position.leverage,
        "liq_fee_rate": _text(fee),
        "liquidation_price": None
        if position.liquidation_price is None
        else _text(position.liquidation_price),
        "margin_asset": position.margin_asset,
        "margin_mode": position.margin_mode,
        "mark": None if position.mark is None else _text(position.mark),
        "position_side": position.position_side,
        "protective_stops": [dict(row) for row in coverage.guards],
        "qty": _text(position.qty),
        "side": position.side,
        "stop": None if stop is None else _text(stop),
        "stop_qty": None if stop_qty is None else _text(stop_qty),
        "symbol": position.symbol,
    }


def _pending_dict(item: dict[str, object]) -> dict[str, object]:
    return item


def _symbol(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return require_symbol(value.strip().upper())
    except SourceError:
        return None


def _decimal(value: object) -> Decimal | None:
    number, problem = _parse_decimal(value)
    if problem is not None or number is None:
        return None
    return number


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _text(number: Decimal) -> str:
    return _format_decimal(number)
