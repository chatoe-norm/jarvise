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

The snapshot file mode is ``SNAPSHOT_FILE_MODE`` (``0o640``): owner read
and write, group read for the Hermes reader group. It is a permission
constant, not a catalog setting. The writer also accepts ``0o600``.
Any other mode is refused.

``ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS`` is the catalog span for section
fetch times. A wider span is ``fetch_spread``. Each stored fetch stamp is
the request-send time. With no second order read, ``order_window`` is set
when the position stamp is not strictly later than both order stamps.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext
from pathlib import Path
from typing import TypeVar, cast

from jarvise_trader.account import AccountContext, AccountPosition, PendingExposure
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.read_settings import catalog_int, require_settings
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import SourceError, require_symbol

ACCOUNT_SNAPSHOT_SCHEMA = "jarvise.hermes.account_snapshot"
ACCOUNT_SNAPSHOT_VERSION = 1
ACCOUNT_SNAPSHOT_NAME = "account_snapshot.json"
DEFAULT_SNAPSHOT_DIR = Path("data/hermes")
# Permission bits, not a tunable quantity. Owner read/write, group read.
SNAPSHOT_FILE_MODE = 0o640
_SNAPSHOT_MODES = frozenset({0o600, 0o640})
# Private token. Only ``build_account_snapshot`` seals a build with it.
_BUILD_SEAL = object()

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
        "order_reread_ms",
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
        "unknown_stop_trigger",
        "missing_order_identity",
        "conflicting_order",
        "unknown_order_qty",
        "unknown_order_shape",
        "unknown_order_state",
        "unverified_stop_type",
        "conflicting_alias",
        "fetch_spread",
        "orders_changed",
        "order_window",
    }
)
_ASCII_DIGITS = re.compile(r"[0-9]+")
_convert_int = int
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


class SnapshotNumberError(Exception):
    """A decimal that cannot be stored. Callers map this to ``bad_number``."""


_R = TypeVar("_R")


def _operand_precision(numbers: Sequence[Decimal], terms: int) -> int:
    """Digits that keep a sum or difference of ``numbers`` exact.

    The span runs from the highest significant place to the lowest, plus
    one digit for each digit of the term count so a carry cannot round.
    Precision is computed from the operands. An inexact result raises
    instead of rounding. Catalog decimal caps already bound the inputs.
    """
    lowest: int | None = None
    highest: int | None = None
    for number in numbers:
        if not number.is_finite():
            raise InvalidOperation
        if number == 0:
            continue
        place = number.adjusted()
        floor = cast(int, number.as_tuple().exponent)
        highest = place if highest is None else max(highest, place)
        lowest = floor if lowest is None else min(lowest, floor)
    if highest is None:
        return 1
    return highest + len(str(terms)) - cast(int, lowest) + 1


def _private_context(numbers: Sequence[Decimal], terms: int) -> Context:
    context = Context(prec=_operand_precision(numbers, terms))
    context.traps[Inexact] = True
    context.traps[Rounded] = True
    return context


def _exact_apply(numbers: Sequence[Decimal], terms: int, run: Callable[[], _R]) -> _R:
    """Run ``run`` in a private context. Rounding becomes ``SnapshotNumberError``."""
    try:
        with localcontext(_private_context(numbers, max(terms, 1))):
            return run()
    except (Inexact, Rounded, InvalidOperation, OverflowError, ValueError):
        raise SnapshotNumberError from None


def _exact_sub(left: Decimal, right: Decimal) -> Decimal:
    return _exact_apply((left, right), 2, lambda: left - right)


def _exact_sum(parts: Sequence[Decimal]) -> Decimal:
    def _add() -> Decimal:
        total = Decimal(0)
        for part in parts:
            total = total + part
        return total

    return _exact_apply(parts, len(parts), _add)


def _cmp(left: Decimal, right: Decimal) -> int:
    """Exact ordering: ``-1``, ``0``, or ``1``. Does not read the caller's precision."""

    def _order() -> int:
        if left < right:
            return -1
        if left > right:
            return 1
        return 0

    return _exact_apply((left, right), 2, _order)


@dataclass(frozen=True, slots=True)
class SnapshotLimits:
    """Catalog caps for one snapshot read or write. Not a document field."""

    max_bytes: int
    max_rows: int
    max_leverage: int
    max_reason_len: int
    max_depth: int
    max_decimal_len: int
    max_decimal_exp: int
    margin_scale: int


_LIMITS: ContextVar[SnapshotLimits] = ContextVar("jarvise_account_snapshot_limits")


def snapshot_limits(settings: TraderSettings) -> SnapshotLimits:
    """Read the account-snapshot caps from an already loaded settings object."""
    return SnapshotLimits(
        max_bytes=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_BYTES"),
        max_rows=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_ROWS"),
        max_leverage=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_LEVERAGE"),
        max_reason_len=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_REASON_LEN"),
        max_depth=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_DEPTH"),
        max_decimal_len=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN"),
        max_decimal_exp=catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP"),
        margin_scale=catalog_int(settings, "ACCOUNT_SNAPSHOT_MARGIN_SCALE"),
    )


@contextmanager
def bind_snapshot_limits(settings: TraderSettings) -> Iterator[SnapshotLimits]:
    """Bind catalog caps for the current snapshot call. Nested calls restore the previous bind."""
    limits = snapshot_limits(settings)
    token = _LIMITS.set(limits)
    try:
        yield limits
    finally:
        _LIMITS.reset(token)


def _limits() -> SnapshotLimits:
    return _LIMITS.get()


def _catalog_default(key: str) -> int:
    spec = next(item for item in settings_catalog() if item.key == key)
    return cast(int, spec.default)


class AccountSnapshotError(ValueError):
    """Writer rejection. ``str`` and ``repr`` are reason codes, not file bytes."""

    def __init__(self, reason: str) -> None:
        safe = "bad_document"
        cap = _catalog_default("ACCOUNT_SNAPSHOT_MAX_REASON_LEN")
        if isinstance(reason, str) and reason.isascii() and reason.isidentifier() and len(reason) <= cap:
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
    order_reread_ms: tuple[int, int] | None


def default_snapshot_dir() -> Path:
    """Return ``data/hermes`` relative to the process cwd. Does not create it."""
    return DEFAULT_SNAPSHOT_DIR


def write_account_snapshot(
    build: object,
    directory: str | Path,
    *,
    settings: TraderSettings | None = None,
    mode: int = SNAPSHOT_FILE_MODE,
) -> Path:
    """Atomically replace ``account_snapshot.json`` in ``directory``.

    ``build`` must be an ``AccountSnapshotBuild`` produced by
    ``build_account_snapshot`` whose document is not ``None``. A raw
    mapping, an unsealed build, and a build with no document are refused.

    The temp file is created beside the destination through a directory
    descriptor, flushed, and moved with ``os.replace``. ``mode`` is passed
    to ``os.open`` and then applied again with ``os.fchmod`` so the process
    umask cannot widen or narrow it. Only ``0o600`` and ``0o640`` are
    accepted. The default is ``SNAPSHOT_FILE_MODE``. A path named
    ``jarvise.db`` and any symlink are refused.
    """
    document = _publishable_document(build)
    checked = _snapshot_mode(mode)
    loaded = _settings(settings)
    with bind_snapshot_limits(loaded):
        return _write_bound(document, directory, loaded, checked)


def _publishable_document(build: object) -> dict[str, object]:
    """Return the sealed builder document, or refuse."""
    from jarvise_trader.account_source import _publishable_snapshot_document

    return _publishable_snapshot_document(build)


def _write_bound(
    document: Mapping[str, object],
    directory: str | Path,
    loaded: TraderSettings,
    mode: int,
) -> Path:
    try:
        parsed, reason = _validate(document, loaded, now_ms=None)
    except RecursionError:
        raise AccountSnapshotError("bad_document") from None
    except AccountSnapshotError:
        raise
    except TypeError:
        raise AccountSnapshotError("bad_type") from None
    except SnapshotNumberError:
        raise AccountSnapshotError("bad_number") from None
    except (ValueError, OverflowError) as exc:
        raise AccountSnapshotError(_public_data_reason(exc, default="bad_document")) from None
    if parsed is None:
        raise AccountSnapshotError(reason)
    try:
        payload = _canonical_bytes(parsed)
    except SnapshotNumberError:
        raise AccountSnapshotError("bad_number") from None
    if len(payload) > _limits().max_bytes:
        raise AccountSnapshotError("too_large")
    dirfd = _open_directory(directory)
    temporary = ""
    try:
        state = _probe_destination(dirfd)
        if state == "symlink":
            raise AccountSnapshotError("symlink")
        if state == "blocked":
            raise AccountSnapshotError("write_failed")
        temporary = ".account-snapshot." + os.urandom(8).hex() + ".tmp"
        _write_temp(dirfd, temporary, payload, mode)
        os.replace(
            temporary,
            ACCOUNT_SNAPSHOT_NAME,
            src_dir_fd=dirfd,
            dst_dir_fd=dirfd,
        )
        temporary = ""
        try:
            os.fsync(dirfd)
        except OSError:
            raise AccountSnapshotError("dir_sync_failed") from None
    except AccountSnapshotError:
        _unlink_at(dirfd, temporary)
        raise
    except OSError:
        _unlink_at(dirfd, temporary)
        raise AccountSnapshotError("write_failed") from None
    else:
        _unlink_at(dirfd, temporary)
    finally:
        os.close(dirfd)
    return Path(directory) / ACCOUNT_SNAPSHOT_NAME


def load_account_context(
    directory: str | Path,
    settings: object,
    now_ms: int,
) -> AccountLoad:
    """Load one snapshot. Bad files yield ``context=None`` and a reason code.

    ``written_at_ms`` in the future, a section time after publication or
    after ``now_ms``, and a ``risk_pct`` outside the catalog
    ``RISK_PCT_SOURCE`` bounds reject the whole file. Age limits are not
    applied here.
    """
    loaded = require_settings(settings)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    with bind_snapshot_limits(loaded):
        return _load_bound(directory, loaded, now_ms)


def _load_bound(directory: str | Path, loaded: TraderSettings, now_ms: int) -> AccountLoad:
    try:
        dirfd = _open_directory(directory)
    except AccountSnapshotError as exc:
        return AccountLoad(None, exc.reason)
    try:
        blob, problem = _read_snapshot(dirfd, _limits().max_bytes)
    except AccountSnapshotError as exc:
        return AccountLoad(None, exc.reason)
    finally:
        os.close(dirfd)
    if problem is not None or blob is None:
        return AccountLoad(None, problem or "bad_document")
    if blob.startswith(b"\xef\xbb\xbf"):
        return AccountLoad(None, "bad_json")
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return AccountLoad(None, "bad_json")
    if _nesting_limit(text, _limits().max_depth):
        return AccountLoad(None, "bad_document")
    try:
        payload = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_pairs,
        )
    except _DuplicateKey:
        return AccountLoad(None, "duplicate_key")
    except (json.JSONDecodeError, ValueError, UnicodeError, RecursionError):
        return AccountLoad(None, "bad_json")
    try:
        parsed, reason = _validate(payload, loaded, now_ms=now_ms)
    except RecursionError:
        return AccountLoad(None, "bad_document")
    except TypeError:
        return AccountLoad(None, "bad_type")
    except SnapshotNumberError:
        return AccountLoad(None, "bad_number")
    except (ValueError, OverflowError) as exc:
        return AccountLoad(None, _public_data_reason(exc, default="bad_document"))
    if parsed is None:
        return AccountLoad(None, reason)
    if parsed.block_reason is not None:
        return AccountLoad(None, parsed.block_reason)
    try:
        context = _to_context(parsed)
    except SnapshotNumberError:
        return AccountLoad(None, "bad_number")
    except (ValueError, TypeError, OverflowError) as exc:
        return AccountLoad(None, _public_data_reason(exc, default="bad_document"))
    outcome = "ok" if context.complete else "incomplete"
    return AccountLoad(context, outcome)


def _os_flag(name: str) -> int | None:
    value = getattr(os, name, None)
    if type(value) is int:
        return value
    return None


def _flag_mask(*names: str) -> int:
    mask = 0
    for name in names:
        flag = _os_flag(name)
        if flag is None:
            raise AccountSnapshotError("unsupported")
        mask |= flag
    return mask


def _open_directory(directory: str | Path) -> int:
    if isinstance(directory, bool) or not isinstance(directory, (str, Path)):
        raise AccountSnapshotError("bad_type")
    if isinstance(directory, str) and directory.strip() == "":
        raise AccountSnapshotError("not_a_directory")
    folder = Path(directory)
    if _named_database(folder):
        raise AccountSnapshotError("refusing_database")
    current, parts = _open_anchor(folder)
    try:
        for part in parts:
            current = _open_component(current, part)
        return current
    except Exception:
        os.close(current)
        raise


def _open_component(current: int, part: str) -> int:
    """Open one path component. A symlink is refused before it is followed."""
    if _component_is_symlink(current, part):
        raise AccountSnapshotError("symlink")
    try:
        opened = os.open(part, _flag_mask("O_RDONLY", "O_DIRECTORY", "O_NOFOLLOW"), dir_fd=current)
    except OSError as exc:
        if exc.errno == errno.ELOOP or _component_is_symlink(current, part):
            raise AccountSnapshotError("symlink") from None
        raise AccountSnapshotError("not_a_directory") from None
    os.close(current)
    return opened


def _component_is_symlink(dirfd: int, part: str) -> bool:
    try:
        info = os.lstat(part, dir_fd=dirfd)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode)


def _open_anchor(folder: Path) -> tuple[int, list[str]]:
    flags = _flag_mask("O_RDONLY", "O_DIRECTORY")
    try:
        if folder.is_absolute():
            return os.open(folder.parts[0], flags), list(folder.parts[1:])
        return os.open(".", flags), list(folder.parts)
    except OSError:
        raise AccountSnapshotError("not_a_directory") from None


def _named_database(path: Path) -> bool:
    return any(part.lower() == "jarvise.db" for part in path.parts)


def _probe_destination(dirfd: int) -> str:
    opened, _size, problem = _open_nofollow(dirfd, ACCOUNT_SNAPSHOT_NAME, blocking=False)
    if problem == "absent":
        return "absent"
    if problem == "symlink":
        return "symlink"
    if opened is None:
        return "blocked"
    os.close(opened)
    return "file"


def _open_nofollow(
    dirfd: int,
    name: str,
    *,
    blocking: bool,
) -> tuple[int | None, int | None, str | None]:
    """Open without following links. A non-regular file is closed before return.

    ``O_NONBLOCK`` keeps a FIFO from waiting on a writer. Blocking mode is
    restored only after ``fstat`` has shown a regular file that will be read.
    """
    try:
        opened = os.open(
            name,
            _flag_mask("O_RDONLY", "O_NOFOLLOW", "O_NONBLOCK"),
            dir_fd=dirfd,
        )
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, None, "absent"
        if exc.errno == errno.ELOOP:
            return None, None, "symlink"
        if exc.errno == errno.ENXIO:
            return None, None, "blocked"
        return None, None, "bad_open"
    try:
        info = os.fstat(opened)
    except OSError:
        os.close(opened)
        return None, None, "bad_open"
    if not stat.S_ISREG(info.st_mode):
        os.close(opened)
        return None, None, "blocked"
    if not blocking:
        return opened, info.st_size, None
    try:
        os.set_blocking(opened, True)
    except OSError:
        os.close(opened)
        return None, None, "bad_open"
    return opened, info.st_size, None


def _write_temp(dirfd: int, name: str, payload: bytes, mode: int) -> None:
    flags = _flag_mask("O_WRONLY", "O_CREAT", "O_EXCL", "O_NOFOLLOW")
    opened = os.open(name, flags, mode, dir_fd=dirfd)
    try:
        os.fchmod(opened, mode)
        view = payload
        while view:
            wrote = os.write(opened, view)
            if wrote <= 0:
                raise OSError
            view = view[wrote:]
        os.fsync(opened)
    finally:
        os.close(opened)


def _unlink_at(dirfd: int, name: str) -> None:
    if name == "":
        return
    try:
        os.unlink(name, dir_fd=dirfd)
    except OSError:
        return


def _read_snapshot(dirfd: int, cap: int) -> tuple[bytes | None, str | None]:
    opened, size, problem = _open_nofollow(dirfd, ACCOUNT_SNAPSHOT_NAME, blocking=True)
    if problem == "absent":
        return None, "missing_file"
    if problem == "symlink":
        return None, "symlink"
    if opened is None or size is None:
        return None, "bad_document"
    try:
        if size > cap:
            return None, "too_large"
        return _read_capped(opened, cap)
    finally:
        os.close(opened)


def _read_capped(opened: int, cap: int) -> tuple[bytes | None, str | None]:
    chunks: list[bytes] = []
    remaining = cap + 1
    while remaining > 0:
        try:
            chunk = os.read(opened, remaining)
        except OSError:
            return None, "bad_document"
        if chunk == b"":
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    blob = b"".join(chunks)
    if len(blob) > cap:
        return None, "too_large"
    return blob, None


def _nesting_limit(text: str, limit: int) -> bool:
    """True when bracket nesting exceeds ``limit``. Strings are not counted."""
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "{[":
            depth += 1
            if depth > limit:
                return True
            continue
        if ch in "}]" and depth > 0:
            depth -= 1
    return False


def _settings(settings: TraderSettings | None) -> TraderSettings:
    if settings is None:
        return load_trader_settings(None, quiet=True)
    return require_settings(settings)


class _DuplicateKey(Exception):
    """A JSON object repeated a member name."""


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build one object. A repeated key is rejected at every nesting level."""
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise _DuplicateKey
        found[key] = value
    return found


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
    cap = snapshot_limits(settings).max_rows
    for key in ("positions", "pending_orders"):
        rows = payload.get(key)
        if isinstance(rows, list) and len(rows) > cap:
            return None, "too_many_rows"
    spread_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS")
    return _interpret(payload, now_ms=now_ms, spread_ms=spread_ms)


def _scan(node: object, depth: int) -> str | None:
    if depth > _limits().max_depth:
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
    spread_ms: int,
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
    if _too_late(as_of, written, now_ms) or _too_late(equity_ms, written, now_ms):
        return None, "future_time"
    for stamp in fetched.values():
        if _too_late(stamp, written, now_ms):
            return None, "future_time"
    positions, problem = _positions(payload.get("positions"), sections, fetched, written, now_ms)
    if problem is not None or positions is None:
        return None, problem or "bad_document"
    pending, problem = _pending(payload.get("pending_orders"), sections, fetched, written, now_ms)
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
    reread, problem = _parse_reread(payload.get("order_reread_ms"), written, now_ms)
    if problem is not None:
        return None, problem
    recomputed = _recompute_reasons(reasons, positions, sections, fetched, reread, spread_ms)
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
        order_reread_ms=reread,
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
    written: int,
    now_ms: int | None,
) -> tuple[tuple[_PositionDoc, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    if not sections["positions"] and raw:
        return None, "bad_document"
    rows: list[_PositionDoc] = []
    for item in raw:
        parsed, problem = _one_position(item, sections, fetched, written, now_ms)
        if problem is not None or parsed is None:
            return None, problem or "bad_document"
        rows.append(parsed)
    return tuple(rows), None


def _one_position(
    item: object,
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
    written: int,
    now_ms: int | None,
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
    if not isinstance(side, str) or side not in _SIDES:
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
    if _too_late(seen, written, now_ms):
        return None, "future_time"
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
    written: int,
    now_ms: int | None,
) -> tuple[tuple[_PendingDoc, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    orders_known = sections["open_orders"] or sections["algo_orders"]
    if not orders_known and raw:
        return None, "bad_document"
    rows: list[_PendingDoc] = []
    for item in raw:
        parsed, problem = _one_pending(item, fetched, written, now_ms)
        if problem is not None or parsed is None:
            return None, problem or "bad_document"
        if not sections[parsed.source]:
            return None, "bad_document"
        rows.append(parsed)
    return tuple(rows), None


def _one_pending(
    item: object,
    fetched: Mapping[str, int],
    written: int,
    now_ms: int | None,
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
    if not isinstance(side, str) or side not in _SIDES:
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
    if _too_late(seen, written, now_ms):
        return None, "future_time"
    source = item.get("source")
    if not isinstance(source, str) or source not in _ORDER_SOURCES:
        return None, "bad_document"
    if source in fetched:
        seen = min(seen, fetched[source])
    if leverage is not None:
        try:
            _reserved_margin(qty, entry, leverage)
        except SnapshotNumberError:
            return None, "bad_number"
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
    if mode is not None and (not isinstance(mode, str) or mode not in _X4_MODES):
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
    if not 1 <= len(reason) <= _limits().max_reason_len:
        return False
    return reason.replace("_", "").isalnum()


def _too_late(stamp: int, written: int, now_ms: int | None) -> bool:
    if now_ms is not None and stamp > now_ms:
        return True
    return stamp > written


def _stop_qty_covers(position: _PositionDoc) -> bool:
    stop_qty = position.stop_qty
    if position.stop is None or stop_qty is None:
        return False
    return _cmp(stop_qty, position.qty) >= 0


def _snapshot_mode(mode: object) -> int:
    """Accept only ``0o600`` or ``0o640``."""
    if isinstance(mode, bool) or not isinstance(mode, int):
        raise AccountSnapshotError("bad_mode")
    if mode not in _SNAPSHOT_MODES:
        raise AccountSnapshotError("bad_mode")
    return mode


def _parse_reread(
    raw: object,
    written: int,
    now_ms: int | None,
) -> tuple[tuple[int, int] | None, str | None]:
    """Read the optional second order-fetch times. Order ids are not stored."""
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        return None, "bad_type"
    if set(raw) != {"open_orders", "algo_orders"}:
        if set(raw) - {"open_orders", "algo_orders"}:
            return None, "unknown_field"
        return None, "bad_document"
    open_ms, problem = _millis(raw.get("open_orders"))
    if problem is not None:
        return None, problem
    algo_ms, problem = _millis(raw.get("algo_orders"))
    if problem is not None:
        return None, problem
    open_at = cast(int, open_ms)
    algo_at = cast(int, algo_ms)
    if _too_late(open_at, written, now_ms) or _too_late(algo_at, written, now_ms):
        return None, "future_time"
    return (open_at, algo_at), None


def _spread_stamps(
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
    reread: tuple[int, int] | None,
) -> list[int]:
    """Fetch times that must sit inside the catalog spread.

    Required sections count when they were supplied. Symbol config and
    leverage brackets count only when the caller supplied them. A second
    order read counts too.
    """
    stamps: list[int] = []
    for name in ("balance", "positions", "open_orders", "algo_orders", "symbol_config", "leverage_brackets"):
        if sections.get(name):
            stamps.append(fetched[name])
    if reread is not None:
        stamps.extend(reread)
    return stamps


def _spread_exceeds(stamps: Sequence[int], limit: int) -> bool:
    if len(stamps) < 2:
        return False
    return max(stamps) - min(stamps) > limit


def _reread_window_ok(fetched: Mapping[str, int], reread: tuple[int, int]) -> bool:
    """True when the position read sits between the two order reads."""
    if any(name not in fetched for name in ("open_orders", "algo_orders", "positions")):
        return False
    start = max(fetched["open_orders"], fetched["algo_orders"])
    end = min(reread)
    position = fetched["positions"]
    return start <= position <= end


def _positions_follow_orders(fetched: Mapping[str, int]) -> bool:
    """True when a single order read does not need ``order_window``.

    Each stamp is the request-send time. The position request must be
    strictly later than both order requests. An equal stamp does not prove
    the orders were sent first. A missing section is not this check.
    """
    needed = ("positions", "open_orders", "algo_orders")
    if any(name not in fetched for name in needed):
        return True
    return fetched["positions"] > max(fetched["open_orders"], fetched["algo_orders"])


def _recompute_reasons(
    reasons: tuple[str, ...],
    positions: Sequence[_PositionDoc],
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
    reread: tuple[int, int] | None,
    spread_ms: int,
) -> set[str]:
    found = set(reasons)
    if _spread_exceeds(_spread_stamps(sections, fetched, reread), spread_ms):
        found.add("fetch_spread")
    if reread is not None and not _reread_window_ok(fetched, reread):
        found.add("order_window")
    elif reread is None and not _positions_follow_orders(fetched):
        found.add("order_window")
    for position in positions:
        if position.position_side is None:
            found.add("missing_position_side")
        elif position.position_side != "BOTH":
            found.add("hedge_mode")
        if position.margin_asset is None:
            found.add("missing_margin_asset")
        elif position.margin_asset != "USDT":
            found.add("non_usdt_margin")
        if position.stop is None and (
            position.close_position or (position.stop_qty is not None and position.stop_qty > 0)
        ):
            found.add("unknown_stop_trigger")
        elif position.close_position and not _stop_qty_covers(position):
            found.add("unknown_order_qty")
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
    trigger = item.stop is not None
    covered = _stop_qty_covers(item)
    has_orders = trigger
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
        reserved = _as_float(_reserved_margin(item.qty, item.entry, item.leverage))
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
        "order_reread_ms": None
        if document.order_reread_ms is None
        else {
            "algo_orders": document.order_reread_ms[1],
            "open_orders": document.order_reread_ms[0],
        },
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
        reserved = _text(_reserved_margin(item.qty, item.entry, item.leverage))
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
    if not _decimal_in_bounds(number, _limits()):
        raise SnapshotNumberError
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    if rendered in {"", "-0"}:
        return "0"
    return rendered


def _decimal_in_bounds(number: Decimal, limits: SnapshotLimits) -> bool:
    if not number.is_finite():
        return False
    magnitude = abs(number.adjusted())
    scale = abs(int(number.as_tuple().exponent))
    if magnitude > limits.max_decimal_exp or scale > limits.max_decimal_exp:
        return False
    as_float = float(number)
    if not math.isfinite(as_float):
        return False
    if number != 0 and as_float == 0.0:
        return False
    return True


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
    limits = _limits()
    if isinstance(value, bool) or value is None:
        return None, "bad_type"
    if isinstance(value, str):
        text = value.strip()
        if text == "" or len(text) > limits.max_decimal_len:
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
    if not _decimal_in_bounds(number, limits):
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


def _ascii_int(text: str) -> int | None:
    """Parse an ASCII integer, or None when the text is not a bounded digit string."""
    if not isinstance(text, str) or not text.isascii():
        return None
    if _ASCII_DIGITS.fullmatch(text) is None:
        return None
    if len(text) > _limits().max_decimal_len:
        return None
    try:
        return _convert_int(text)
    except (ValueError, TypeError, OverflowError):
        return None


def _scaled_units(qty: Decimal, entry: Decimal, leverage: int, scale: int) -> int:
    """Exact numerator of ``ceil(qty * entry / leverage)`` at ``scale`` places."""
    qty_numer, qty_denom = qty.as_integer_ratio()
    entry_numer, entry_denom = entry.as_integer_ratio()
    numer = qty_numer * entry_numer * (10**scale)
    denom = qty_denom * entry_denom * leverage
    return (numer + denom - 1) // denom


def _from_scaled_units(units: int, scale: int) -> Decimal:
    """Build ``units * 10**-scale`` without the caller's Decimal context.

    Precision is the integer's digit count plus ``scale``. ``Inexact`` and
    ``Rounded`` are trapped, so a short context raises instead of rounding.
    """
    context = Context(prec=len(str(abs(units))) + scale)
    context.traps[Inexact] = True
    context.traps[Rounded] = True
    with localcontext(context):
        return Decimal(units).scaleb(-scale)


def _reserved_margin(qty: Decimal, entry: Decimal, leverage: int) -> Decimal:
    """Ceil ``qty * entry / leverage`` to the catalog storage scale.

    The quotient is an exact scaled-integer division. The scaled Decimal is
    built in a private context, so ambient precision cannot round it down.
    """
    scale = _limits().margin_scale
    try:
        rounded = _from_scaled_units(_scaled_units(qty, entry, leverage, scale), scale)
    except (InvalidOperation, Inexact, Rounded, ValueError, OverflowError):
        raise SnapshotNumberError from None
    if not _decimal_in_bounds(rounded, _limits()):
        raise SnapshotNumberError
    return rounded


def _public_data_reason(exc: BaseException, *, default: str) -> str:
    """Map a data exception to a reason code. The exception text is not kept."""
    raw = exc.args[0] if exc.args else ""
    text = raw if isinstance(raw, str) else ""
    if text.isascii() and text.isidentifier() and 1 <= len(text) <= 64:
        return text
    return default


def _leverage(value: object) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, "bad_type"
    if isinstance(value, str):
        number = _ascii_int(value.strip())
        if number is None:
            return None, "bad_number"
    elif isinstance(value, int):
        number = value
    else:
        return None, "bad_type"
    if not 1 <= number <= _limits().max_leverage:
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
