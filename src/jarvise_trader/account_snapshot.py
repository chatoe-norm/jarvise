"""Versioned account-snapshot document, atomic writer, and fail-closed reader.

The schema is ``jarvise.hermes.account_snapshot`` version 1. The file name
is ``account_snapshot.json``. Neither is a catalog setting. The writer
replaces that file inside a caller-supplied directory. The default
directory is ``data/hermes`` and is used only when a caller asks for it.

The reader rebuilds an ``AccountContext``. It recomputes ``complete``,
``orders_complete``, stop coverage, and reserved margin. A document flag
does not make a book complete. Staleness stays in ``assess_account``.

No function in this module reads the process environment. Failures are
reason codes. Messages and ``repr`` do not include file bytes.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import cast

from jarvise_trader.account import AccountContext, AccountPosition, PendingExposure
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.read_settings import catalog_int, require_settings
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import SourceError, require_symbol

ACCOUNT_SNAPSHOT_SCHEMA = "jarvise.hermes.account_snapshot"
ACCOUNT_SNAPSHOT_VERSION = 1
ACCOUNT_SNAPSHOT_NAME = "account_snapshot.json"
DEFAULT_SNAPSHOT_DIR = Path("data/hermes")

SECTION_NAMES: tuple[str, ...] = (
    "balance",
    "positions",
    "open_orders",
    "algo_orders",
    "symbol_config",
    "leverage_brackets",
)
_REQUIRED_SECTIONS: frozenset[str] = frozenset({"balance", "positions", "open_orders", "algo_orders"})
_ORDER_SOURCES: frozenset[str] = frozenset({"open_orders", "algo_orders"})
_TOP_KEYS: frozenset[str] = frozenset(
    {
        "as_of_ms",
        "available_usdt",
        "complete",
        "equity_as_of_ms",
        "fetched_at_ms",
        "incomplete_reasons",
        "liquidation_fee_rate",
        "maintenance_margin_rate",
        "new_margin_mode",
        "orders_complete",
        "pause_active",
        "pause_reason",
        "pending_orders",
        "positions",
        "risk_pct",
        "schema",
        "sections",
        "version",
        "wallet_usdt",
        "written_at_ms",
        "x4_mode",
        "x4_remaining",
    }
)
_POSITION_KEYS: frozenset[str] = frozenset(
    {
        "close_position",
        "entry",
        "isolated_margin",
        "last_seen_ms",
        "leverage",
        "liquidation_price",
        "margin_asset",
        "margin_mode",
        "mark",
        "position_side",
        "qty",
        "side",
        "stop",
        "stop_qty",
        "symbol",
    }
)
_PENDING_KEYS: frozenset[str] = frozenset(
    {
        "entry",
        "last_seen_ms",
        "leverage",
        "qty",
        "reserved_margin_usdt",
        "side",
        "source",
        "symbol",
    }
)
INCOMPLETE_REASONS: frozenset[str] = frozenset(
    {
        "bad_brackets",
        "bad_leverage",
        "bad_margin_mode",
        "hedge_mode",
        "leverage_conflict",
        "margin_mode_conflict",
        "missing_algo_orders",
        "missing_margin_asset",
        "missing_open_orders",
        "missing_position_side",
        "missing_positions",
        "non_usdt_margin",
    }
)
_MARGIN_MODES: frozenset[str] = frozenset({"isolated", "cross"})
_X4_MODES: frozenset[str] = frozenset({"warn", "block"})
_SIDES: frozenset[str] = frozenset({"long", "short"})
_POSITION_SIDES: frozenset[str] = frozenset({"BOTH", "LONG", "SHORT"})
_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "accountid",
        "algoid",
        "api_key",
        "apikey",
        "clientalgoid",
        "clientorderid",
        "email",
        "kyc",
        "listenkey",
        "orderid",
        "secret",
        "signature",
    }
)
_MAX_DEPTH = 8
_MAX_DIGITS = 128


class AccountSnapshotError(ValueError):
    """Writer rejection. ``str`` and ``repr`` are reason codes, not file bytes."""

    def __init__(self, reason: str) -> None:
        safe = "bad_document"
        if isinstance(reason, str) and reason.isascii() and reason.isidentifier() and len(reason) <= 64:
            safe = reason
        self.reason = safe
        super().__init__(safe)

    def __repr__(self) -> str:
        return "AccountSnapshotError(reason=" + self.reason + ")"


@dataclass(frozen=True, slots=True, repr=False)
class AccountLoad:
    """Reader result. ``context`` is ``None`` when the file cannot be used."""

    context: AccountContext | None
    reason: str

    def __repr__(self) -> str:
        present = self.context is not None
        return f"AccountLoad(reason={self.reason!r}, has_context={present})"


@dataclass(frozen=True, slots=True)
class _PositionDoc:
    symbol: str
    side: str
    qty: Decimal
    entry: Decimal
    mark: Decimal | None
    liquidation_price: Decimal | None
    leverage: int | None
    margin_mode: str | None
    isolated_margin: Decimal | None
    stop: Decimal | None
    stop_qty: Decimal | None
    close_position: bool
    position_side: str | None
    margin_asset: str | None
    last_seen_ms: int


@dataclass(frozen=True, slots=True)
class _PendingDoc:
    symbol: str
    side: str
    qty: Decimal
    entry: Decimal
    leverage: int | None
    last_seen_ms: int
    source: str


@dataclass(frozen=True, slots=True)
class _SnapshotDoc:
    written_at_ms: int
    as_of_ms: int
    equity_as_of_ms: int
    wallet: Decimal
    available: Decimal
    positions: tuple[_PositionDoc, ...]
    pending: tuple[_PendingDoc, ...]
    sections: Mapping[str, bool]
    fetched_at_ms: Mapping[str, int]
    reasons: tuple[str, ...]
    pause_active: bool | None
    pause_reason: str | None
    x4_mode: str | None
    x4_remaining: int | None
    risk_pct: Decimal | None
    maintenance_margin_rate: Decimal | None
    liquidation_fee_rate: Decimal | None
    new_margin_mode: str | None
    orders_complete: bool
    complete: bool
    block_reason: str | None


def default_snapshot_dir() -> Path:
    """Return ``data/hermes`` relative to the process cwd. Does not create it."""
    return DEFAULT_SNAPSHOT_DIR


def write_account_snapshot(
    document: Mapping[str, object],
    directory: str | Path,
    *,
    settings: TraderSettings | None = None,
) -> Path:
    """Atomically replace ``account_snapshot.json`` in ``directory``.

    The temp file is created in the same directory, flushed, and moved with
    ``os.replace``. A path named ``jarvise.db`` and any symlink are refused.
    This function does not change the resulting file mode.
    """
    if not isinstance(document, Mapping):
        raise AccountSnapshotError("bad_type")
    folder = _directory(directory)
    loaded = _settings(settings)
    parsed, reason = _validate(document, loaded, now_ms=None)
    if parsed is None:
        raise AccountSnapshotError(reason)
    payload = _canonical_bytes(parsed)
    cap = catalog_int(loaded, "ACCOUNT_SNAPSHOT_MAX_BYTES")
    if len(payload) > cap:
        raise AccountSnapshotError("too_large")
    target = folder / ACCOUNT_SNAPSHOT_NAME
    if target.is_symlink():
        raise AccountSnapshotError("symlink")
    token = os.urandom(8).hex()
    temporary = folder / f".account-snapshot.{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(os.fspath(temporary), flags, 0o666)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(os.fspath(temporary), os.fspath(target))
    except OSError:
        _remove_file(temporary)
        raise AccountSnapshotError("write_failed") from None
    _remove_file(temporary)
    return target


def load_account_context(
    directory: str | Path,
    settings: object,
    now_ms: int,
) -> AccountLoad:
    """Load one snapshot. Bad files yield ``context=None`` and a reason code.

    ``written_at_ms`` in the future and a ``risk_pct`` outside the catalog
    ``RISK_PCT_SOURCE`` bounds reject the whole file. Age limits are not
    applied here.
    """
    loaded = require_settings(settings)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    try:
        folder = _directory(directory)
    except AccountSnapshotError as exc:
        return AccountLoad(None, exc.reason)
    target = folder / ACCOUNT_SNAPSHOT_NAME
    cap = catalog_int(loaded, "ACCOUNT_SNAPSHOT_MAX_BYTES")
    try:
        if target.is_symlink():
            return AccountLoad(None, "symlink")
        if not target.is_file():
            if target.exists():
                return AccountLoad(None, "bad_document")
            return AccountLoad(None, "missing_file")
        info = target.lstat()
    except OSError:
        return AccountLoad(None, "bad_document")
    if info.st_size > cap:
        return AccountLoad(None, "too_large")
    try:
        blob = target.read_bytes()
    except OSError:
        return AccountLoad(None, "bad_document")
    if blob.startswith(b"\xef\xbb\xbf"):
        return AccountLoad(None, "bad_json")
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return AccountLoad(None, "bad_json")
    try:
        payload = json.loads(text, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError, UnicodeError):
        return AccountLoad(None, "bad_json")
    parsed, reason = _validate(payload, loaded, now_ms=now_ms)
    if parsed is None:
        return AccountLoad(None, reason)
    if parsed.block_reason is not None:
        return AccountLoad(None, parsed.block_reason)
    context = _to_context(parsed)
    outcome = "ok" if context.complete else "incomplete"
    return AccountLoad(context, outcome)


def _directory(directory: str | Path) -> Path:
    if isinstance(directory, bool) or not isinstance(directory, (str, Path)):
        raise AccountSnapshotError("bad_type")
    if isinstance(directory, str) and directory.strip() == "":
        raise AccountSnapshotError("not_a_directory")
    folder = Path(directory)
    if _named_database(folder):
        raise AccountSnapshotError("refusing_database")
    if folder.is_symlink():
        raise AccountSnapshotError("symlink")
    if not folder.is_dir():
        raise AccountSnapshotError("not_a_directory")
    return folder


def _named_database(path: Path) -> bool:
    return any(part.lower() == "jarvise.db" for part in path.parts)


def _remove_file(path: Path) -> None:
    if path.exists():
        path.unlink()


def _settings(settings: TraderSettings | None) -> TraderSettings:
    if settings is None:
        return load_trader_settings(None, quiet=True)
    return require_settings(settings)


def _reject_constant(name: str) -> None:
    del name
    raise ValueError("bad_number")


def _validate(
    payload: object,
    settings: TraderSettings,
    *,
    now_ms: int | None,
) -> tuple[_SnapshotDoc | None, str]:
    scanned = _scan(payload, 0)
    if scanned is not None:
        return None, scanned
    if not isinstance(payload, Mapping):
        return None, "bad_type"
    unknown = set(payload) - _TOP_KEYS
    if unknown:
        return None, "unknown_field"
    missing = _TOP_KEYS - set(payload)
    if missing:
        return None, "bad_document"
    schema = payload.get("schema")
    if schema != ACCOUNT_SNAPSHOT_SCHEMA:
        return None, "bad_schema"
    version = payload.get("version")
    if isinstance(version, bool) or version != ACCOUNT_SNAPSHOT_VERSION:
        return None, "bad_version"
    cap = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_ROWS")
    for key in ("positions", "pending_orders"):
        rows = payload.get(key)
        if isinstance(rows, list) and len(rows) > cap:
            return None, "too_many_rows"
    return _interpret(payload, now_ms=now_ms)


def _scan(node: object, depth: int) -> str | None:
    if depth > _MAX_DEPTH:
        return "bad_document"
    if isinstance(node, Mapping):
        for key in node:
            if not isinstance(key, str):
                return "bad_type"
            folded = key.strip().lower()
            if folded.startswith("partner") or folded in _FORBIDDEN_KEYS:
                return "forbidden_field"
        for value in node.values():
            found = _scan(value, depth + 1)
            if found is not None:
                return found
        return None
    if isinstance(node, list):
        for item in node:
            found = _scan(item, depth + 1)
            if found is not None:
                return found
    return None


def _interpret(
    payload: Mapping[str, object],
    *,
    now_ms: int | None,
) -> tuple[_SnapshotDoc | None, str]:
    written, problem = _millis(payload.get("written_at_ms"))
    if problem is not None or written is None:
        return None, problem or "bad_type"
    as_of, problem = _millis(payload.get("as_of_ms"))
    if problem is not None or as_of is None:
        return None, problem or "bad_type"
    equity_at, problem = _millis(payload.get("equity_as_of_ms"))
    if problem is not None:
        return None, problem
    equity_ms = cast(int, equity_at)
    if now_ms is not None and written > now_ms:
        return None, "future_written"
    wallet, problem = _required_decimal(payload.get("wallet_usdt"), allow_zero=True)
    if problem is not None or wallet is None:
        return None, problem or "bad_number"
    available, problem = _required_decimal(payload.get("available_usdt"), allow_zero=True)
    if problem is not None:
        return None, problem
    available_usdt = cast(Decimal, available)
    sections, fetched, problem = _sections(payload.get("sections"), payload.get("fetched_at_ms"))
    if problem is not None or sections is None or fetched is None:
        return None, problem or "bad_document"
    reasons, problem = _reasons(payload.get("incomplete_reasons"))
    if problem is not None or reasons is None:
        return None, problem or "bad_document"
    if not isinstance(payload.get("complete"), bool) or not isinstance(payload.get("orders_complete"), bool):
        return None, "bad_type"
    positions, problem = _positions(payload.get("positions"), sections, fetched)
    if problem is not None or positions is None:
        return None, problem or "bad_document"
    pending, problem = _pending(payload.get("pending_orders"), sections, fetched)
    if problem is not None or pending is None:
        return None, problem or "bad_document"
    status, problem = _status(payload)
    if problem is not None:
        return None, problem
    pause_active, pause_reason, x4_mode, x4_remaining = cast(
        tuple[bool | None, str | None, str | None, int | None],
        status,
    )
    risk, problem = _optional_decimal(payload.get("risk_pct"))
    if problem is not None:
        return None, problem
    if risk is not None and (risk <= 0 or not _risk_in_catalog(risk)):
        return None, "risk_pct"
    maintenance, problem = _optional_decimal(payload.get("maintenance_margin_rate"))
    if problem is not None:
        return None, problem
    if maintenance is not None and (maintenance <= 0 or maintenance > 1):
        return None, "bad_number"
    fee, problem = _optional_decimal(payload.get("liquidation_fee_rate"))
    if problem is not None:
        return None, problem
    if fee is not None and (fee < 0 or fee > 1):
        return None, "bad_number"
    mode, problem = _margin_mode(payload.get("new_margin_mode"))
    if problem is not None:
        return None, problem
    recomputed = _recompute_reasons(reasons, positions)
    as_of_used = min([as_of, *fetched.values()])
    equity_used = min(equity_ms, fetched["balance"]) if sections["balance"] else equity_ms
    orders_complete = sections["open_orders"] and sections["algo_orders"]
    structural = all(sections[name] for name in _REQUIRED_SECTIONS)
    complete = structural and not recomputed
    block = _block_reason(positions)
    document = _SnapshotDoc(
        written_at_ms=written,
        as_of_ms=as_of_used,
        equity_as_of_ms=equity_used,
        wallet=wallet,
        available=available_usdt,
        positions=positions,
        pending=pending,
        sections=sections,
        fetched_at_ms=fetched,
        reasons=tuple(sorted(recomputed)),
        pause_active=pause_active,
        pause_reason=pause_reason,
        x4_mode=x4_mode,
        x4_remaining=x4_remaining,
        risk_pct=risk,
        maintenance_margin_rate=maintenance,
        liquidation_fee_rate=fee,
        new_margin_mode=mode,
        orders_complete=orders_complete,
        complete=complete,
        block_reason=block,
    )
    return document, "ok" if complete else "incomplete"


def _sections(
    raw_sections: object,
    raw_fetched: object,
) -> tuple[dict[str, bool] | None, dict[str, int] | None, str | None]:
    if not isinstance(raw_sections, Mapping) or not isinstance(raw_fetched, Mapping):
        return None, None, "bad_type"
    if set(raw_sections) != set(SECTION_NAMES):
        if set(raw_sections) - set(SECTION_NAMES):
            return None, None, "unknown_field"
        return None, None, "bad_document"
    sections: dict[str, bool] = {}
    for name in SECTION_NAMES:
        flag = raw_sections.get(name)
        if not isinstance(flag, bool):
            return None, None, "bad_type"
        sections[name] = flag
    if set(raw_fetched) - set(SECTION_NAMES):
        return None, None, "unknown_field"
    fetched: dict[str, int] = {}
    for name in SECTION_NAMES:
        present = name in raw_fetched
        if present != sections[name]:
            return None, None, "bad_document"
        if not present:
            continue
        stamp, problem = _millis(raw_fetched.get(name))
        if problem is not None or stamp is None:
            return None, None, problem or "bad_type"
        fetched[name] = stamp
    return sections, fetched, None


def _reasons(raw: object) -> tuple[tuple[str, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    found: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in INCOMPLETE_REASONS:
            return None, "bad_document"
        if item not in found:
            found.append(item)
    return tuple(found), None


def _positions(
    raw: object,
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
) -> tuple[tuple[_PositionDoc, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    if not sections["positions"] and raw:
        return None, "bad_document"
    rows: list[_PositionDoc] = []
    for item in raw:
        parsed, problem = _one_position(item, sections, fetched)
        if problem is not None or parsed is None:
            return None, problem or "bad_document"
        rows.append(parsed)
    return tuple(rows), None


def _one_position(
    item: object,
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
) -> tuple[_PositionDoc | None, str | None]:
    if not isinstance(item, Mapping):
        return None, "bad_type"
    if set(item) != _POSITION_KEYS:
        if set(item) - _POSITION_KEYS:
            return None, "unknown_field"
        return None, "bad_document"
    symbol = _symbol(item.get("symbol"))
    if symbol is None:
        return None, "bad_document"
    side = item.get("side")
    if side not in _SIDES:
        return None, "bad_document"
    qty, problem = _required_decimal(item.get("qty"), allow_zero=False)
    if problem is not None or qty is None:
        return None, problem or "bad_number"
    entry, problem = _required_decimal(item.get("entry"), allow_zero=False)
    if problem is not None or entry is None:
        return None, problem or "bad_number"
    mark, problem = _positive_optional(item.get("mark"))
    if problem is not None:
        return None, problem
    liquidation, problem = _positive_optional(item.get("liquidation_price"))
    if problem is not None:
        return None, problem
    leverage, problem = _leverage(item.get("leverage"))
    if problem is not None:
        return None, problem
    mode, problem = _margin_mode(item.get("margin_mode"))
    if problem is not None:
        return None, problem
    isolated, problem = _non_negative_optional(item.get("isolated_margin"))
    if problem is not None:
        return None, problem
    stop, problem = _positive_optional(item.get("stop"))
    if problem is not None:
        return None, problem
    stop_qty, problem = _non_negative_optional(item.get("stop_qty"))
    if problem is not None:
        return None, problem
    close_position = item.get("close_position")
    if not isinstance(close_position, bool):
        return None, "bad_type"
    position_side, problem = _position_side(item.get("position_side"))
    if problem is not None:
        return None, problem
    asset, problem = _asset(item.get("margin_asset"))
    if problem is not None:
        return None, problem
    seen, problem = _millis(item.get("last_seen_ms"))
    if problem is not None or seen is None:
        return None, problem or "bad_type"
    seen = min(seen, fetched["positions"])
    return (
        _PositionDoc(
            symbol=symbol,
            side=side,
            qty=qty,
            entry=entry,
            mark=mark,
            liquidation_price=liquidation,
            leverage=leverage,
            margin_mode=mode,
            isolated_margin=isolated,
            stop=stop,
            stop_qty=stop_qty,
            close_position=close_position,
            position_side=position_side,
            margin_asset=asset,
            last_seen_ms=seen,
        ),
        None,
    )


def _pending(
    raw: object,
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
) -> tuple[tuple[_PendingDoc, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    orders_known = sections["open_orders"] or sections["algo_orders"]
    if not orders_known and raw:
        return None, "bad_document"
    rows: list[_PendingDoc] = []
    for item in raw:
        parsed, problem = _one_pending(item, fetched)
        if problem is not None or parsed is None:
            return None, problem or "bad_document"
        if not sections[parsed.source]:
            return None, "bad_document"
        rows.append(parsed)
    return tuple(rows), None


def _one_pending(
    item: object,
    fetched: Mapping[str, int],
) -> tuple[_PendingDoc | None, str | None]:
    if not isinstance(item, Mapping):
        return None, "bad_type"
    if set(item) != _PENDING_KEYS:
        if set(item) - _PENDING_KEYS:
            return None, "unknown_field"
        return None, "bad_document"
    symbol = _symbol(item.get("symbol"))
    if symbol is None:
        return None, "bad_document"
    side = item.get("side")
    if side not in _SIDES:
        return None, "bad_document"
    qty, problem = _required_decimal(item.get("qty"), allow_zero=False)
    if problem is not None or qty is None:
        return None, problem or "bad_number"
    entry, problem = _required_decimal(item.get("entry"), allow_zero=False)
    if problem is not None or entry is None:
        return None, problem or "bad_number"
    leverage, problem = _leverage(item.get("leverage"))
    if problem is not None:
        return None, problem
    reserved, problem = _optional_decimal(item.get("reserved_margin_usdt"))
    if problem is not None:
        return None, problem
    del reserved
    seen, problem = _millis(item.get("last_seen_ms"))
    if problem is not None or seen is None:
        return None, problem or "bad_type"
    source = item.get("source")
    if source not in _ORDER_SOURCES:
        return None, "bad_document"
    if source in fetched:
        seen = min(seen, fetched[source])
    return (
        _PendingDoc(
            symbol=symbol,
            side=str(side),
            qty=qty,
            entry=entry,
            leverage=leverage,
            last_seen_ms=seen,
            source=str(source),
        ),
        None,
    )


def _status(
    payload: Mapping[str, object],
) -> tuple[tuple[bool | None, str | None, str | None, int | None] | None, str | None]:
    pause = payload.get("pause_active")
    if pause is not None and not isinstance(pause, bool):
        return None, "bad_type"
    reason = payload.get("pause_reason")
    if reason is not None:
        if not isinstance(reason, str) or not _pause_reason_ok(reason):
            return None, "bad_document"
    mode = payload.get("x4_mode")
    if mode is not None and mode not in _X4_MODES:
        return None, "bad_document"
    remaining, problem = _optional_millis(payload.get("x4_remaining"))
    if problem is not None:
        return None, problem
    return (
        pause,
        reason if isinstance(reason, str) else None,
        mode if isinstance(mode, str) else None,
        remaining,
    ), None


def _pause_reason_ok(reason: str) -> bool:
    if not reason.isascii():
        return False
    if not 1 <= len(reason) <= 64:
        return False
    return reason.replace("_", "").isalnum()


def _recompute_reasons(reasons: tuple[str, ...], positions: Sequence[_PositionDoc]) -> set[str]:
    found = set(reasons)
    for position in positions:
        if position.position_side is None:
            found.add("missing_position_side")
        elif position.position_side != "BOTH":
            found.add("hedge_mode")
        if position.margin_asset is None:
            found.add("missing_margin_asset")
        elif position.margin_asset != "USDT":
            found.add("non_usdt_margin")
    return found


def _block_reason(positions: Sequence[_PositionDoc]) -> str | None:
    symbols = [position.symbol for position in positions]
    if len(symbols) == len(set(symbols)):
        return None
    if any(position.position_side not in {None, "BOTH"} for position in positions):
        return "hedge_mode"
    return "duplicate_symbol"


def _to_context(document: _SnapshotDoc) -> AccountContext:
    positions = tuple(_to_position(item) for item in document.positions)
    pending = tuple(_to_pending(item) for item in document.pending)
    return AccountContext(
        wallet_usdt=_as_float(document.wallet),
        available_usdt=_as_float(document.available),
        as_of_ms=document.as_of_ms,
        equity_as_of_ms=document.equity_as_of_ms,
        positions=positions,
        complete=document.complete,
        risk_pct=None if document.risk_pct is None else _as_float(document.risk_pct),
        pause_active=document.pause_active,
        pause_reason=document.pause_reason,
        x4_mode=document.x4_mode,
        x4_remaining=document.x4_remaining,
        pending_orders=pending,
        orders_complete=document.orders_complete,
        maintenance_margin_rate=(
            None if document.maintenance_margin_rate is None else _as_float(document.maintenance_margin_rate)
        ),
        liquidation_fee_rate=(
            None if document.liquidation_fee_rate is None else _as_float(document.liquidation_fee_rate)
        ),
        new_margin_mode=document.new_margin_mode,
    )


def _to_position(item: _PositionDoc) -> AccountPosition:
    covered = item.close_position or (item.stop_qty is not None and item.stop_qty >= item.qty)
    has_orders = (
        item.close_position or item.stop is not None or (item.stop_qty is not None and item.stop_qty > 0)
    )
    return AccountPosition(
        symbol=item.symbol,
        side=item.side,
        qty=_as_float(item.qty),
        entry=_as_float(item.entry),
        last_seen_ms=item.last_seen_ms,
        stop=None if item.stop is None else _as_float(item.stop),
        stop_covered=covered,
        leverage=item.leverage,
        margin_mode=item.margin_mode,
        isolated_margin=None if item.isolated_margin is None else _as_float(item.isolated_margin),
        liquidation_price=None if item.liquidation_price is None else _as_float(item.liquidation_price),
        mark=None if item.mark is None else _as_float(item.mark),
        has_open_orders=has_orders,
    )


def _to_pending(item: _PendingDoc) -> PendingExposure:
    reserved: float | None = None
    if item.leverage is not None:
        reserved = _as_float(item.qty * item.entry / Decimal(item.leverage))
    return PendingExposure(
        symbol=item.symbol,
        side=item.side,
        qty=_as_float(item.qty),
        entry=_as_float(item.entry),
        last_seen_ms=item.last_seen_ms,
        reduce_only=False,
        reserved_margin_usdt=reserved,
    )


def _as_float(number: Decimal) -> float:
    return float(number)


def _canonical_bytes(document: _SnapshotDoc) -> bytes:
    payload = {
        "schema": ACCOUNT_SNAPSHOT_SCHEMA,
        "version": ACCOUNT_SNAPSHOT_VERSION,
        "written_at_ms": document.written_at_ms,
        "as_of_ms": document.as_of_ms,
        "equity_as_of_ms": document.equity_as_of_ms,
        "wallet_usdt": _text(document.wallet),
        "available_usdt": _text(document.available),
        "positions": [_position_dict(item) for item in document.positions],
        "pending_orders": [_pending_dict(item) for item in document.pending],
        "orders_complete": document.orders_complete,
        "complete": document.complete,
        "incomplete_reasons": list(document.reasons),
        "sections": {name: document.sections[name] for name in SECTION_NAMES},
        "fetched_at_ms": {
            name: document.fetched_at_ms[name] for name in SECTION_NAMES if name in document.fetched_at_ms
        },
        "pause_active": document.pause_active,
        "pause_reason": document.pause_reason,
        "x4_mode": document.x4_mode,
        "x4_remaining": document.x4_remaining,
        "risk_pct": None if document.risk_pct is None else _text(document.risk_pct),
        "maintenance_margin_rate": (
            None if document.maintenance_margin_rate is None else _text(document.maintenance_margin_rate)
        ),
        "liquidation_fee_rate": (
            None if document.liquidation_fee_rate is None else _text(document.liquidation_fee_rate)
        ),
        "new_margin_mode": document.new_margin_mode,
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return text.encode("utf-8")


def _position_dict(item: _PositionDoc) -> dict[str, object]:
    return {
        "close_position": item.close_position,
        "entry": _text(item.entry),
        "isolated_margin": None if item.isolated_margin is None else _text(item.isolated_margin),
        "last_seen_ms": item.last_seen_ms,
        "leverage": item.leverage,
        "liquidation_price": None if item.liquidation_price is None else _text(item.liquidation_price),
        "margin_asset": item.margin_asset,
        "margin_mode": item.margin_mode,
        "mark": None if item.mark is None else _text(item.mark),
        "position_side": item.position_side,
        "qty": _text(item.qty),
        "side": item.side,
        "stop": None if item.stop is None else _text(item.stop),
        "stop_qty": None if item.stop_qty is None else _text(item.stop_qty),
        "symbol": item.symbol,
    }


def _pending_dict(item: _PendingDoc) -> dict[str, object]:
    reserved: str | None = None
    if item.leverage is not None:
        reserved = _text(item.qty * item.entry / Decimal(item.leverage))
    return {
        "entry": _text(item.entry),
        "last_seen_ms": item.last_seen_ms,
        "leverage": item.leverage,
        "qty": _text(item.qty),
        "reserved_margin_usdt": reserved,
        "side": item.side,
        "source": item.source,
        "symbol": item.symbol,
    }


def _text(number: Decimal) -> str:
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    if rendered in {"", "-0"}:
        return "0"
    return rendered


def _millis(value: object) -> tuple[int | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None, "bad_type"
    if value < 0:
        return None, "bad_number"
    return value, None


def _optional_millis(value: object) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    return _millis(value)


def _parse_decimal(value: object) -> tuple[Decimal | None, str | None]:
    if isinstance(value, bool) or value is None:
        return None, "bad_type"
    if isinstance(value, str):
        text = value.strip()
        if text == "" or len(text) > _MAX_DIGITS:
            return None, "bad_number"
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None, "bad_number"
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None, "bad_number"
        number = Decimal(str(value))
    elif isinstance(value, Decimal):
        number = value
    else:
        return None, "bad_type"
    if not number.is_finite():
        return None, "bad_number"
    if not math.isfinite(float(number)):
        return None, "bad_number"
    return number, None


def _required_decimal(value: object, *, allow_zero: bool) -> tuple[Decimal | None, str | None]:
    number, problem = _parse_decimal(value)
    if problem is not None or number is None:
        return None, problem or "bad_number"
    if number < 0 or (not allow_zero and number == 0):
        return None, "bad_number"
    return number, None


def _optional_decimal(value: object) -> tuple[Decimal | None, str | None]:
    if value is None:
        return None, None
    return _parse_decimal(value)


def _positive_optional(value: object) -> tuple[Decimal | None, str | None]:
    number, problem = _optional_decimal(value)
    if problem is not None or number is None:
        return None, problem
    if number <= 0:
        return None, "bad_number"
    return number, None


def _non_negative_optional(value: object) -> tuple[Decimal | None, str | None]:
    number, problem = _optional_decimal(value)
    if problem is not None or number is None:
        return None, problem
    if number < 0:
        return None, "bad_number"
    return number, None


def _leverage(value: object) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, "bad_type"
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None, "bad_number"
        number = int(text)
    elif isinstance(value, int):
        number = value
    else:
        return None, "bad_type"
    if not 1 <= number <= 125:
        return None, "bad_number"
    return number, None


def _margin_mode(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "bad_type"
    folded = value.strip().lower()
    if folded == "crossed":
        folded = "cross"
    if folded not in _MARGIN_MODES:
        return None, "bad_document"
    return folded, None


def _position_side(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "bad_type"
    side = value.strip().upper()
    if side not in _POSITION_SIDES:
        return None, "bad_document"
    return side, None


def _asset(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "bad_type"
    asset = value.strip().upper()
    if asset == "":
        return None, None
    try:
        require_symbol(asset)
    except SourceError:
        return None, "bad_document"
    return asset, None


def _symbol(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return require_symbol(value.strip().upper())
    except SourceError:
        return None


def _risk_in_catalog(number: Decimal) -> bool:
    spec = next(item for item in settings_catalog() if item.key == "RISK_PCT_SOURCE")
    low = Decimal(str(spec.minimum))
    high = Decimal(str(spec.maximum))
    return low <= number <= high
