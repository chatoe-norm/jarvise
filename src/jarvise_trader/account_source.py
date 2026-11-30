"""Build an account snapshot from payloads the caller already fetched.

No I/O and no HTTP. ``None`` for a section means that fetch failed or did
not run. Wallet figures come only from the USDT balance row. Protective
coverage, ``orders_complete``, reserved margin, and ``complete`` are
derived here. Callers cannot pass those flags in.

This repo places protective stops through ``POST /fapi/v1/algoOrder`` as
well as regular ``/fapi/v1/order`` stops, so open algo orders are a
required section. ``assist_exchange_stop`` is not a coverage source.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import cast

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_SCHEMA,
    ACCOUNT_SNAPSHOT_VERSION,
    SECTION_NAMES,
    SnapshotNumberError,
    _limits,
    _parse_decimal,
    bind_snapshot_limits,
)
from jarvise_trader.account_snapshot import (
    _text as _format_decimal,
)
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.read_settings import catalog_int, require_settings
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import SourceError, require_symbol

_STOP_TYPES = frozenset({"STOP", "STOP_MARKET"})
_DONE = frozenset(
    {
        "CANCELED",
        "CANCELLED",
        "EXPIRED",
        "EXPIRED_IN_MATCH",
        "FILLED",
        "FINISHED",
        "REJECTED",
        "TRIGGERED",
    }
)
_WORKING = frozenset({"ACCEPTED", "NEW", "PARTIALLY_FILLED", "PENDING_NEW", "WORKING"})
_ZERO = frozenset({"", "0", "0.0", "0.00000000"})


@dataclass(frozen=True, slots=True, repr=False)
class AccountSnapshotBuild:
    """A document, or ``document=None`` when no snapshot can be published."""

    document: dict[str, object] | None
    reason: str

    @property
    def usable(self) -> bool:
        return self.document is not None

    def __repr__(self) -> str:
        return f"AccountSnapshotBuild(reason={self.reason!r}, usable={self.document is not None})"


@dataclass(frozen=True, slots=True)
class _Config:
    leverage_state: str
    leverage: int | None
    mode_state: str
    mode: str | None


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


@dataclass(frozen=True, slots=True)
class _Working:
    symbol: str | None
    book_side: str | None
    otype: str
    reduce_only: bool
    close_position: bool
    position_side: str | None
    position_side_present: bool
    remaining: Decimal | None
    qty_known: bool
    stop_price: Decimal | None
    entry_price: Decimal | None
    seen_ms: int
    source: str
    identity: str | None
    conflict: bool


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
                settings=loaded,
            )
    except SnapshotNumberError:
        return _unusable("bad_number")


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
    for name in SECTION_NAMES:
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
        {name: tables[name] is not None for name in SECTION_NAMES},
        written_at_ms,
    )
    if isinstance(times, str):
        return _unusable(times)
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
    working, fatal = _working_orders(
        tables["open_orders"],
        tables["algo_orders"],
        times,
    )
    if fatal is not None:
        return _unusable(fatal)
    if tables["open_orders"] is None:
        reasons.append("missing_open_orders")
    if tables["algo_orders"] is None:
        reasons.append("missing_algo_orders")
    settled, order_reasons = _settle_orders(working)
    reasons.extend(order_reasons)
    pending = _pending(settled, configs)
    position_rows_out: list[dict[str, object]] = []
    if tables["positions"] is not None:
        for position in opened:
            stop, stop_qty, close_position, cover_reasons = _coverage(position, settled)
            reasons.extend(cover_reasons)
            position_rows_out.append(
                _position_dict(position, (stop, stop_qty, close_position), times["positions"])
            )
    unique = tuple(dict.fromkeys(reasons))
    orders_complete = tables["open_orders"] is not None and tables["algo_orders"] is not None
    complete = not unique
    document: dict[str, object] = {
        "schema": ACCOUNT_SNAPSHOT_SCHEMA,
        "version": ACCOUNT_SNAPSHOT_VERSION,
        "written_at_ms": written_at_ms,
        "as_of_ms": min(times.values()),
        "equity_as_of_ms": times["balance"],
        "wallet_usdt": _text(wallet[0]),
        "available_usdt": _text(wallet[1]),
        "positions": position_rows_out,
        "pending_orders": [_pending_dict(item) for item in pending],
        "orders_complete": orders_complete,
        "complete": complete,
        "incomplete_reasons": sorted(unique),
        "sections": {name: tables[name] is not None for name in SECTION_NAMES},
        "fetched_at_ms": {name: stamp for name, stamp in times.items()},
        "pause_active": status.pause_active,
        "pause_reason": status.pause_reason,
        "x4_mode": status.x4_mode,
        "x4_remaining": status.x4_remaining,
        "risk_pct": None if status.risk_pct is None else _text(status.risk_pct),
        "maintenance_margin_rate": None if maintenance is None else _text(maintenance),
        "liquidation_fee_rate": None if status.liquidation_fee is None else _text(status.liquidation_fee),
        "new_margin_mode": status.new_margin_mode,
    }
    return AccountSnapshotBuild(document, "ok" if complete else "incomplete")


def _unusable(reason: str) -> AccountSnapshotBuild:
    return AccountSnapshotBuild(None, reason)


def _as_rows(raw: object) -> list[Mapping[str, object]] | str:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return "bad_type"
    rows: list[Mapping[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return "bad_type"
        rows.append(item)
    return rows


def _fetch_times(raw: object, present: Mapping[str, bool], written_at_ms: int) -> dict[str, int] | str:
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
    fee = _fraction(liquidation_fee_rate, positive=False)
    if isinstance(fee, str):
        return "bad_status"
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
    if not positive and (number < 0 or number > 1):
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
        text = raw.strip()
        if not text.isdigit():
            return "bad", None
        number = int(text)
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
    isolated = _optional_non_negative(row, "isolatedMargin")
    if isinstance(isolated, str):
        return "bad_position"
    position_side, side_reason = _position_side(row)
    if position_side == "bad":
        return "bad_position"
    asset, asset_reason = _margin_asset(row)
    if asset == "bad":
        return "bad_position"
    leverage, leverage_reason = _resolve_leverage(row, configs.get(symbol))
    mode, mode_reason = _resolve_mode(row, configs.get(symbol))
    reasons = tuple(
        reason for reason in (side_reason, asset_reason, leverage_reason, mode_reason) if reason is not None
    )
    return _Opened(
        symbol=symbol,
        side="long" if amount > 0 else "short",
        qty=abs(amount),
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


def _optional_positive(
    row: Mapping[str, object],
    key: str,
    *,
    blank_ok: bool = False,
) -> Decimal | None | str:
    if key not in row:
        return None if blank_ok else "missing"
    raw = row.get(key)
    if blank_ok and _blank_or_zero(raw):
        return None
    number = _decimal(raw)
    if number is None or number <= 0:
        return "bad"
    return number


def _optional_non_negative(row: Mapping[str, object], key: str) -> Decimal | None | str:
    if key not in row or _blank(row.get(key)):
        return None
    number = _decimal(row.get(key))
    if number is None or number < 0:
        return "bad"
    return number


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


def _working_orders(
    open_rows: list[Mapping[str, object]] | None,
    algo_rows: list[Mapping[str, object]] | None,
    times: Mapping[str, int],
) -> tuple[tuple[_Working, ...], str | None]:
    found: list[_Working] = []
    for source, rows in (("open_orders", open_rows), ("algo_orders", algo_rows)):
        if rows is None:
            continue
        for row in rows:
            state = _order_state(row, source)
            if state == "done":
                continue
            if source == "open_orders" and state != "working":
                return (), "bad_order"
            parsed = _one_order(row, times[source], source, state)
            if isinstance(parsed, str):
                return (), parsed
            if parsed is not None:
                found.append(parsed)
    return tuple(found), None


def _order_state(row: Mapping[str, object], source: str) -> str:
    if "status" in row:
        raw = row.get("status")
    elif "algoStatus" in row:
        raw = row.get("algoStatus")
    elif source == "algo_orders":
        return "missing"
    else:
        return "working"
    if not isinstance(raw, str) or raw.strip() == "":
        return "unknown"
    status = raw.strip().upper()
    if source == "algo_orders" and status == "TRIGGERED":
        # Assist treats only NEW as an untriggered algo stop. TRIGGERED is not a known quantity.
        return "unknown"
    if status in _DONE:
        return "done"
    if status in _WORKING:
        return "working"
    return "unknown"


def _one_order(
    row: Mapping[str, object],
    seen_ms: int,
    source: str,
    state: str,
) -> _Working | str | None:
    symbol = _symbol(row.get("symbol")) if "symbol" in row else None
    if "symbol" in row and symbol is None:
        return "bad_order"
    book_side = _book_side(row.get("side"))
    if "side" in row and book_side is None:
        return "bad_order"
    side_state, position_side = _order_position_side(row)
    if side_state == "bad":
        return "bad_order"
    otype = _order_type(row)
    close_position = _truthy(row.get("closePosition"))
    reduce_only = _truthy(row.get("reduceOnly")) or close_position
    looks_protective = (
        otype in _STOP_TYPES and reduce_only and book_side in {"BUY", "SELL"} and symbol is not None
    )
    qty_state, remaining = _remaining(row, source, state)
    if qty_state == "bad":
        return "bad_order"
    stop_state, stop_price = _named_price(row, ("stopPrice", "triggerPrice"))
    entry_state, entry_price = _named_price(row, ("price",))
    if entry_state == "bad":
        return "bad_order"
    if stop_state == "bad" and not looks_protective:
        return "bad_order"
    if entry_price is None and stop_state == "value":
        entry_price = stop_price
    if stop_state != "value":
        stop_price = None
    if not reduce_only:
        if qty_state == "value" and remaining == 0:
            return None
        if symbol is None or book_side is None or qty_state == "none":
            return "bad_order"
        if qty_state == "value" and (remaining is None or entry_price is None):
            return "bad_order"
    qty_known = qty_state == "value" and remaining is not None
    return _Working(
        symbol=symbol,
        book_side=book_side,
        otype=otype,
        reduce_only=reduce_only,
        close_position=close_position,
        position_side=position_side,
        position_side_present=side_state == "present",
        remaining=remaining if qty_known else None,
        qty_known=qty_known,
        stop_price=stop_price,
        entry_price=entry_price,
        seen_ms=seen_ms,
        source=source,
        identity=_identity(row, source),
        conflict=False,
    )


def _book_side(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    side = value.strip().upper()
    if side in {"BUY", "SELL"}:
        return side
    return None


def _order_type(row: Mapping[str, object]) -> str:
    for key in ("type", "orderType"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().upper()
    return ""


def _order_position_side(row: Mapping[str, object]) -> tuple[str, str | None]:
    if "positionSide" not in row or _blank(row.get("positionSide")):
        return "absent", None
    raw = row.get("positionSide")
    if not isinstance(raw, str):
        return "bad", None
    side = raw.strip().upper()
    if side not in {"BOTH", "LONG", "SHORT"}:
        return "bad", None
    return "present", side


def _remaining(row: Mapping[str, object], source: str, state: str) -> tuple[str, Decimal | None]:
    key = "origQty" if "origQty" in row else "quantity" if "quantity" in row else ""
    if key == "":
        return "none", None
    orig = _decimal(row.get(key))
    if orig is None or orig < 0:
        return "bad", None
    if source == "algo_orders" and (state != "working" or not _status_new(row)):
        return "unknown", None
    if source == "algo_orders":
        if "executedQty" in row and not _blank_or_zero(row.get("executedQty")):
            executed = _decimal(row.get("executedQty"))
            if executed is None or executed < 0:
                return "bad", None
            if executed != 0:
                return "unknown", None
        return "value", orig
    if "executedQty" not in row:
        return "unknown", None
    executed = _decimal(row.get("executedQty"))
    if executed is None or executed < 0:
        return "bad", None
    if executed == 0 and not _status_new(row):
        return "unknown", None
    if executed > orig:
        return "bad", None
    return "value", orig - executed


def _status_new(row: Mapping[str, object]) -> bool:
    raw = row.get("status") if "status" in row else row.get("algoStatus")
    return isinstance(raw, str) and raw.strip().upper() == "NEW"


def _identity(row: Mapping[str, object], source: str) -> str | None:
    key = "algoId" if source == "algo_orders" else "orderId"
    if key not in row:
        return None
    raw = row.get(key)
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        number = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text.isdigit() or text != str(int(text)):
            return None
        number = int(text)
    else:
        return None
    if number <= 0:
        return None
    return str(number)


def _named_price(row: Mapping[str, object], keys: tuple[str, ...]) -> tuple[str, Decimal | None]:
    saw_bad = False
    for key in keys:
        if key not in row:
            continue
        raw = row.get(key)
        if _blank_or_zero(raw):
            continue
        number = _decimal(raw)
        if number is None or number <= 0:
            saw_bad = True
            continue
        return "value", number
    if saw_bad:
        return "bad", None
    return "none", None


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true"}
    return False


def _coverage(
    position: _Opened,
    orders: Sequence[_Working],
) -> tuple[Decimal | None, Decimal | None, bool, tuple[str, ...]]:
    matched = [order for order in orders if _protective(order, position)]
    if not matched:
        return None, None, False, ()
    reasons: list[str] = []
    for order in matched:
        if order.identity is None:
            reasons.append("missing_order_identity")
        if order.conflict:
            reasons.append("conflicting_order")
        if order.stop_price is None:
            reasons.append("unknown_stop_trigger")
        if not order.close_position and not order.qty_known:
            reasons.append("unknown_order_qty")
    if reasons:
        return None, None, False, tuple(dict.fromkeys(reasons))
    close_position = any(order.close_position for order in matched)
    prices = [cast(Decimal, order.stop_price) for order in matched]
    stop = cast(Decimal, _farthest(position.entry, position.side, prices))
    if close_position:
        return stop, position.qty, True, ()
    total = Decimal(0)
    for order in matched:
        total += cast(Decimal, order.remaining)
    return stop, total, False, ()


def _settle_orders(orders: Sequence[_Working]) -> tuple[tuple[_Working, ...], tuple[str, ...]]:
    reasons: list[str] = []
    grouped: dict[tuple[str, str], list[_Working]] = {}
    loose: list[_Working] = []
    for order in orders:
        if not order.qty_known and _needs_quantity(order):
            reasons.append("unknown_order_qty")
        if order.identity is None:
            if _needs_identity(order):
                reasons.append("missing_order_identity")
            loose.append(order)
            continue
        grouped.setdefault((order.source, order.identity), []).append(order)
    kept = list(loose)
    for group in grouped.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        if all(_same_order(group[0], other) for other in group[1:]):
            kept.append(group[0])
            continue
        reasons.append("conflicting_order")
        kept.append(replace(group[0], conflict=True, remaining=None, qty_known=False, stop_price=None))
    return tuple(kept), tuple(dict.fromkeys(reasons))


def _needs_identity(order: _Working) -> bool:
    if order.reduce_only and order.otype in _STOP_TYPES and order.symbol is not None:
        return True
    return not order.reduce_only and order.symbol is not None and order.book_side is not None


def _needs_quantity(order: _Working) -> bool:
    if order.close_position and order.stop_price is not None:
        return False
    if order.reduce_only and order.otype in _STOP_TYPES:
        return True
    return not order.reduce_only and order.symbol is not None


def _same_order(left: _Working, right: _Working) -> bool:
    return (
        left.symbol == right.symbol
        and left.book_side == right.book_side
        and left.otype == right.otype
        and left.reduce_only == right.reduce_only
        and left.close_position == right.close_position
        and left.position_side == right.position_side
        and left.position_side_present == right.position_side_present
        and left.remaining == right.remaining
        and left.qty_known == right.qty_known
        and left.stop_price == right.stop_price
        and left.entry_price == right.entry_price
        and left.source == right.source
    )


def _protective(order: _Working, position: _Opened) -> bool:
    if order.symbol != position.symbol or order.otype not in _STOP_TYPES or not order.reduce_only:
        return False
    closing = "SELL" if position.side == "long" else "BUY"
    if order.book_side != closing:
        return False
    if not order.position_side_present:
        return True
    expected = position.position_side if position.position_side is not None else "BOTH"
    return order.position_side == expected


def _farthest(entry: Decimal, side: str, prices: Sequence[Decimal]) -> Decimal | None:
    chosen: Decimal | None = None
    for price in prices:
        if chosen is None or _is_farther(entry, side, price, chosen):
            chosen = price
    return chosen


def _is_farther(entry: Decimal, side: str, candidate: Decimal, current: Decimal) -> bool:
    if abs(candidate - entry) != abs(current - entry):
        return abs(candidate - entry) > abs(current - entry)
    if side == "long":
        return candidate < current
    return candidate > current


def _pending(
    orders: Sequence[_Working],
    configs: Mapping[str, _Config],
) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []
    for order in orders:
        if order.reduce_only or order.conflict or order.identity is None or not order.qty_known:
            continue
        symbol = cast(str, order.symbol)
        remaining = cast(Decimal, order.remaining)
        entry = cast(Decimal, order.entry_price)
        book_side = cast(str, order.book_side)
        leverage = _config_leverage(configs.get(symbol))
        reserved = None if leverage is None else remaining * entry / Decimal(leverage)
        rows.append(
            {
                "entry": _text(entry),
                "last_seen_ms": order.seen_ms,
                "leverage": leverage,
                "qty": _text(remaining),
                "reserved_margin_usdt": None if reserved is None else _text(reserved),
                "side": "long" if book_side == "BUY" else "short",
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
    coverage: tuple[Decimal | None, Decimal | None, bool],
    seen_ms: int,
) -> dict[str, object]:
    stop, stop_qty, close_position = coverage
    return {
        "close_position": close_position,
        "entry": _text(position.entry),
        "isolated_margin": None if position.isolated_margin is None else _text(position.isolated_margin),
        "last_seen_ms": seen_ms,
        "leverage": position.leverage,
        "liquidation_price": None
        if position.liquidation_price is None
        else _text(position.liquidation_price),
        "margin_asset": position.margin_asset,
        "margin_mode": position.margin_mode,
        "mark": None if position.mark is None else _text(position.mark),
        "position_side": position.position_side,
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


def _blank_or_zero(value: object) -> bool:
    if _blank(value) or value == 0:
        return True
    return isinstance(value, str) and value.strip() in _ZERO


def _text(number: Decimal) -> str:
    return _format_decimal(number)
