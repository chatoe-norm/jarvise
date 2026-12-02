"""Versioned account-snapshot document, atomic writer, and fail-closed reader.

Before S10: schema version 2 is the only accepted document. Version 1 files
are ``bad_version``. The file name is ``account_snapshot.json``. A failed
publisher leaves ``account_snapshot.marker.json`` in the same directory.
The reader checks the marker first.

The directory is the absolute catalog path ``ACCOUNT_SNAPSHOT_DIR``.
Relative paths are ``bad_path``. The reader requires the file owner uid
``ACCOUNT_SNAPSHOT_EXPECTED_UID``, refuses group or world write on the
file, and refuses a directory the reader's effective credentials can write.
``ST_RDONLY`` waives owner-write and ``os.access(W_OK)`` only. Group-write
when the reader is in the directory group, and other-write, stay refused.
If that flag cannot be read, the mode-bit check is unchanged.

``body_sha256`` is sha256 of the canonical JSON with that field removed.
There is no HMAC. A mismatch is ``bad_digest``.

The reader rebuilds an ``AccountContext``. Stored ``complete`` must agree
with the stored reason list. Effective complete also requires the structural
sections and the recomputed reasons. ``risk_pct`` in the file is bounds-checked
and then ignored. Staleness of ``generated_at_ms`` is applied by
``load_and_assess``.

No function in this module reads the process environment. Failures are
reason codes. Messages and ``repr`` do not include file bytes.

The snapshot file mode is ``SNAPSHOT_FILE_MODE`` (``0o640``): owner read
and write, group read for the Hermes reader group. It is a permission
constant, not a catalog setting. The writer also accepts ``0o600``.
Any other mode is refused.

``ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS`` is the catalog span for section
fetch times. A wider span is ``fetch_spread``. Every supplied section and
the second order read need an explicit receive stamp. A missing receive,
or a receive earlier than its send, is ``order_window``. The position send
must be strictly after both order receives. A second order send must be
strictly after the position receive. Second-read receives count in both
the order check and the fetch span.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext
from pathlib import Path
from typing import TypeVar, cast

from jarvise_trader.account import (
    AccountAssessment,
    AccountContext,
    AccountPosition,
    PendingExposure,
    assess_account,
)
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.read_settings import catalog_bool, catalog_int, catalog_str, require_settings
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import SourceError, require_symbol

ACCOUNT_SNAPSHOT_SCHEMA = "jarvise.hermes.account_snapshot"
ACCOUNT_SNAPSHOT_VERSION = 2
ACCOUNT_SNAPSHOT_NAME = "account_snapshot.json"
MARKER_SCHEMA = "jarvise.hermes.account_snapshot_marker"
MARKER_NAME = "account_snapshot.marker.json"
MARKER_REASONS = frozenset({"writer_failed", "clock_skew", "rate_limited", "key_unsafe"})
# Permission bits, not a tunable quantity. Owner read/write, group read.
SNAPSHOT_FILE_MODE = 0o640
_SNAPSHOT_MODES = frozenset({0o600, 0o640})
_SEAL_KIND = "jarvise.account_snapshot.seal.v2"

SECTION_NAMES: tuple[str, ...] = (
    "balance",
    "positions",
    "open_orders",
    "algo_orders",
    "symbol_config",
    "leverage_brackets",
    "account_summary",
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
        "multi_assets_mode",
        "new_margin_mode",
        "body_sha256",
        "generated_at_ms",
        "order_reread_ms",
        "order_reread_recv_ms",
        "order_sections_present",
        "pause_active",
        "received_at_ms",
        "pause_reason",
        "pending_orders",
        "positions",
        "risk_pct",
        "schema",
        "sections",
        "version",
        "wallet_usdt",
        "warnings",
        "written_at_ms",
        "x4_mode",
        "x4_remaining",
    }
)
_WARNING_CODES = frozenset(
    {"balance_check_warn", "contract_price_trigger", "liq_fee_estimated", "orphan_stop"}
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
        "liq_fee_rate",
        "mark",
        "position_side",
        "protective_stops",
        "qty",
        "side",
        "stop",
        "stop_qty",
        "symbol",
    }
)
_GUARD_KEYS: frozenset[str] = frozenset({"close_position", "price", "qty"})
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
        "missing_second_read",
        "stop_beyond_liquidation",
        "stop_through_mark",
        "stop_partial_qty",
        "multi_assets_mode",
        "multi_assets_unknown",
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


def _private_context(
    numbers: Sequence[Decimal],
    terms: int,
    precision: int | None = None,
) -> Context:
    """A trapped context. ``precision`` sizes one product; sums derive it."""
    width = _operand_precision(numbers, terms) if precision is None else precision
    context = Context(prec=width)
    context.traps[Inexact] = True
    context.traps[Rounded] = True
    return context


def _exact_apply(
    numbers: Sequence[Decimal],
    terms: int,
    run: Callable[[], _R],
    *,
    precision: int | None = None,
) -> _R:
    """Run ``run`` in a private context. Rounding becomes ``SnapshotNumberError``."""
    try:
        with localcontext(_private_context(numbers, max(terms, 1), precision)):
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
    generated_at_ms: int | None = None
    warnings: tuple[str, ...] = ()
    codes: tuple[str, ...] = ()

    def __repr__(self) -> str:
        present = self.context is not None
        return f"AccountLoad(reason={self.reason!r}, has_context={present})"


@dataclass(frozen=True, slots=True)
class _GuardStop:
    price: Decimal
    qty: Decimal
    close_position: bool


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
    protective_stops: tuple[_GuardStop, ...]
    liq_fee_rate: Decimal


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
    generated_at_ms: int
    warnings: tuple[str, ...]
    received_at_ms: dict[str, int]


def default_snapshot_dir(settings: TraderSettings | None = None) -> Path:
    """Return the absolute catalog directory. Does not create it.

    ``settings=None`` uses catalog defaults and does not read the process
    environment. A passed snapshot overrides ``ACCOUNT_SNAPSHOT_DIR``.
    A relative catalog value is ``bad_path``.
    """
    loaded = load_trader_settings(None, quiet=True) if settings is None else require_settings(settings)
    raw = catalog_str(loaded, "ACCOUNT_SNAPSHOT_DIR")
    folder = Path(raw)
    if not folder.is_absolute() or ".." in folder.parts:
        raise AccountSnapshotError("bad_path")
    return folder


class _SealCap:
    """Opaque capability. Only ``_issue_seal`` inserts it into the registry."""

    __slots__ = ("__weakref__",)


_SEALED: weakref.WeakKeyDictionary[_SealCap, bytes] = weakref.WeakKeyDictionary()


def _issue_seal(payload: bytes) -> _SealCap:
    """Bind a fresh capability to the exact bytes the builder just produced."""
    cap = _SealCap()
    _SEALED[cap] = bytes(payload)
    return cap


def _sealed_bytes(cap: object) -> bytes | None:
    """Return the payload a builder capability was issued for."""
    if type(cap) is not _SealCap:
        return None
    return _SEALED.get(cap)


def seal_token(digest: str) -> tuple[str, str]:
    """Public pair of the seal kind and a digest. It does not authorize a write."""
    return (_SEAL_KIND, digest)


def canonical_body_bytes(payload: Mapping[str, object]) -> bytes:
    """Canonical JSON of ``payload`` with ``body_sha256`` removed."""
    body = {key: value for key, value in payload.items() if key != "body_sha256"}
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def refresh_body_sha256(payload: dict[str, object]) -> str:
    """Store ``body_sha256`` over the other fields. Returns the digest."""
    digest = hashlib.sha256(canonical_body_bytes(payload)).hexdigest()
    payload["body_sha256"] = digest
    return digest


def _bytes_match_digest(body: bytes, digest: str) -> bool:
    """True when ``body`` is the canonical file for ``digest``."""
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(parsed, dict):
        return False
    if hashlib.sha256(canonical_body_bytes(parsed)).hexdigest() != digest:
        return False
    expected, _expected_digest = sealed_document_bytes(parsed)
    return expected == body


def sealed_document_bytes(payload: Mapping[str, object]) -> tuple[bytes, str]:
    """Return canonical file bytes and the digest those bytes commit to."""
    digest = hashlib.sha256(canonical_body_bytes(payload)).hexdigest()
    full = dict(payload)
    full["body_sha256"] = digest
    raw = json.dumps(
        full,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return raw, digest


def write_account_snapshot(
    build: object,
    directory: str | Path,
    *,
    settings: TraderSettings | None = None,
    mode: int = SNAPSHOT_FILE_MODE,
) -> Path:
    """Atomically replace ``account_snapshot.json`` in ``directory``.

    ``build`` must be an ``AccountSnapshotBuild`` produced by
    ``build_account_snapshot`` whose sealed bytes are not ``None``. A raw
    mapping, an unsealed build, and a build with no document are refused.
    The writer writes those bytes. It does not read ``build.document``.
    A successful write then removes ``account_snapshot.marker.json``.

    The temp file is created beside the destination through a directory
    descriptor, flushed, and moved with ``os.replace``. ``mode`` is passed
    to ``os.open`` and then applied again with ``os.fchmod`` so the process
    umask cannot widen or narrow it. Only ``0o600`` and ``0o640`` are
    accepted. The default is ``SNAPSHOT_FILE_MODE``. A path named
    ``jarvise.db`` and any symlink are refused.
    """
    payload = _publishable_document(build)
    checked = _snapshot_mode(mode)
    loaded = _settings(settings)
    with bind_snapshot_limits(loaded):
        return _write_bound(payload, directory, loaded, checked)


def _publishable_document(build: object) -> bytes:
    """Return the sealed builder bytes, or refuse."""
    from jarvise_trader.account_source import _publishable_snapshot_bytes

    return _publishable_snapshot_bytes(build)


def _write_bound(
    payload: bytes,
    directory: str | Path,
    loaded: TraderSettings,
    mode: int,
) -> Path:
    if len(payload) > _limits().max_bytes:
        raise AccountSnapshotError("too_large")
    try:
        parsed_json = json.loads(
            payload.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_pairs,
        )
        parsed, reason = _validate(parsed_json, loaded, now_ms=None)
    except RecursionError:
        raise AccountSnapshotError("bad_document") from None
    except AccountSnapshotError:
        raise
    except _DuplicateKey:
        raise AccountSnapshotError("duplicate_key") from None
    except TypeError:
        raise AccountSnapshotError("bad_type") from None
    except SnapshotNumberError:
        raise AccountSnapshotError("bad_number") from None
    except (ValueError, OverflowError, UnicodeError, json.JSONDecodeError) as exc:
        raise AccountSnapshotError(_public_data_reason(exc, default="bad_document")) from None
    if parsed is None:
        raise AccountSnapshotError(reason)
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
        _remove_marker(dirfd)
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


def remove_account_snapshot(directory: str | Path) -> None:
    """Remove ``account_snapshot.json``. A missing file is success.

    A symlink is ``symlink``. Anything that is not a regular file is
    ``write_failed``. The directory is not removed.
    """
    dirfd = _open_directory(directory)
    try:
        _remove_snapshot_file(dirfd)
    finally:
        os.close(dirfd)


def _remove_snapshot_file(dirfd: int) -> None:
    state = _probe_destination(dirfd)
    if state == "absent":
        return
    if state == "symlink":
        raise AccountSnapshotError("symlink")
    if state != "file":
        raise AccountSnapshotError("write_failed")
    try:
        os.unlink(ACCOUNT_SNAPSHOT_NAME, dir_fd=dirfd)
    except FileNotFoundError:
        return
    except OSError:
        raise AccountSnapshotError("write_failed") from None
    try:
        os.fsync(dirfd)
    except OSError:
        raise AccountSnapshotError("dir_sync_failed") from None


def load_account_context(
    directory: str | Path,
    settings: object,
    now_ms: int,
) -> AccountLoad:
    """Load one snapshot. Bad files yield ``context=None`` and a reason code.

    ``written_at_ms`` in the future, a section time after publication or
    after ``now_ms``, and a ``risk_pct`` outside the catalog
    ``RISK_PCT_SOURCE`` bounds reject the whole file. Age limits are not
    applied here. A marker file is checked first and blocks the snapshot.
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
    expected_uid = catalog_int(loaded, "ACCOUNT_SNAPSHOT_EXPECTED_UID")
    folder = Path(directory)
    try:
        marker, marker_problem = _read_named(
            dirfd,
            MARKER_NAME,
            _limits().max_bytes,
            missing="absent",
            expected_uid=expected_uid,
            directory=folder,
        )
        if marker_problem != "absent":
            if marker_problem is not None or marker is None:
                return AccountLoad(None, marker_problem or "bad_document")
            return AccountLoad(None, _marker_reason(marker, now_ms))
        blob, problem = _read_named(
            dirfd,
            ACCOUNT_SNAPSHOT_NAME,
            _limits().max_bytes,
            missing="missing_file",
            expected_uid=expected_uid,
            directory=folder,
        )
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
    return AccountLoad(
        context,
        outcome,
        parsed.generated_at_ms,
        parsed.warnings,
        parsed.reasons,
    )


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
    if not folder.is_absolute() or ".." in folder.parts:
        raise AccountSnapshotError("bad_path")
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


def open_directory(directory: str | Path) -> int:
    """Open every component without following symlinks. The caller closes the fd."""
    return _open_directory(directory)


def open_anchor(folder: Path) -> tuple[int, list[str]]:
    """Open the anchor directory without following symlinks. The caller closes the fd."""
    return _open_anchor(folder)


def open_component(current: int, part: str) -> int:
    """Open one child directory. A symlink raises. ``current`` is closed on success."""
    return _open_component(current, part)


def component_is_symlink(dirfd: int, part: str) -> bool:
    """True when ``part`` is a symlink in the directory ``dirfd``."""
    return _component_is_symlink(dirfd, part)


def write_file_no_follow(dirfd: int, name: str, payload: bytes, mode: int) -> None:
    """Create ``name`` under ``dirfd`` without following a symlink."""
    _write_temp(dirfd, name, payload, mode)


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


def _remove_marker(dirfd: int) -> None:
    """Drop the marker after a good snapshot replace. A missing marker is fine."""
    try:
        os.unlink(MARKER_NAME, dir_fd=dirfd)
    except FileNotFoundError:
        return
    except OSError:
        raise AccountSnapshotError("write_failed") from None
    try:
        os.fsync(dirfd)
    except OSError:
        raise AccountSnapshotError("dir_sync_failed") from None


def _gid_can_write(gid: int) -> bool:
    if gid == os.getegid():
        return True
    return gid in os.getgroups()


def _mount_readonly(dirfd: int) -> bool | None:
    """Whether ``dirfd`` sits on a read-only filesystem.

    ``True`` means ``ST_RDONLY`` is set, so the reader cannot create or
    change a file there. ``None`` means the flag could not be read. Callers
    then keep the mode-bit check and do not treat the mount as read-only.
    """
    readonly_bit = _os_flag("ST_RDONLY")
    if readonly_bit is None:
        return None
    try:
        info = os.fstatvfs(dirfd)
    except OSError:
        return None
    bits = getattr(info, "f_flag", None)
    if type(bits) is not int:
        return None
    return (bits & readonly_bit) != 0


def _directory_writable(dirfd: int, directory: Path) -> bool | None:
    """Whether the reader's effective credentials can write ``directory``.

    ``None`` means the directory descriptor could not be stated. Callers
    refuse that case. Ownership of the snapshot file does not waive this.
    ``ST_RDONLY`` waives owner-write and ``os.access(W_OK)`` only. Group
    write, when the reader is in the directory group, and other-write stay
    writable, so a loose mode is still refused.
    """
    try:
        info = os.fstat(dirfd)
    except OSError:
        return None
    readonly = _mount_readonly(dirfd) is True
    mode = stat.S_IMODE(info.st_mode)
    if not readonly and os.geteuid() == info.st_uid and mode & stat.S_IWUSR:
        return True
    if mode & stat.S_IWGRP and _gid_can_write(info.st_gid):
        return True
    if mode & stat.S_IWOTH:
        return True
    if readonly:
        return False
    return os.access(os.fspath(directory), os.W_OK, effective_ids=True, follow_symlinks=False)


def _owner_mode(
    info: os.stat_result,
    expected_uid: int,
    directory: Path,
    dirfd: int,
) -> str | None:
    """Refuse a surprising owner, a group/world-writable file, or a writable dir."""
    if stat.S_IMODE(info.st_mode) & 0o022:
        return "bad_mode"
    if info.st_uid != expected_uid:
        return "bad_owner"
    writable = _directory_writable(dirfd, directory)
    if writable is None:
        return "bad_document"
    if writable:
        return "bad_mode"
    return None


def _read_named(
    dirfd: int,
    name: str,
    cap: int,
    *,
    missing: str,
    expected_uid: int,
    directory: Path,
) -> tuple[bytes | None, str | None]:
    opened, size, problem = _open_nofollow(dirfd, name, blocking=True)
    if problem == "absent":
        return None, missing
    if problem == "symlink":
        return None, "symlink"
    if opened is None or size is None:
        return None, "bad_document"
    try:
        try:
            info = os.fstat(opened)
        except OSError:
            return None, "bad_document"
        gate = _owner_mode(info, expected_uid, directory, dirfd)
        if gate is not None:
            return None, gate
        if size > cap:
            return None, "too_large"
        return _read_capped(opened, cap)
    finally:
        os.close(opened)


def _marker_reason(blob: bytes, now_ms: int) -> str:
    """Return the marker's reason, or ``bad_document`` when the marker is unusable."""
    if blob.startswith(b"\xef\xbb\xbf"):
        return "bad_document"
    try:
        payload = json.loads(
            blob.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_pairs,
        )
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError, _DuplicateKey):
        return "bad_document"
    if not isinstance(payload, Mapping):
        return "bad_document"
    try:
        if set(payload) != {"schema", "version", "reason", "generated_at_ms", "body_sha256"}:
            return "bad_document"
        if payload.get("schema") != MARKER_SCHEMA or payload.get("version") != ACCOUNT_SNAPSHOT_VERSION:
            return "bad_document"
        reason = payload.get("reason")
        if not isinstance(reason, str) or reason not in MARKER_REASONS:
            return "bad_document"
        generated, problem = _millis(payload.get("generated_at_ms"))
        if problem is not None or generated is None or generated > now_ms:
            return "bad_document"
        if _check_digest(payload) is not None:
            return "bad_document"
    except (TypeError, ValueError, AttributeError):
        return "bad_document"
    return reason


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
    digest_problem = _check_digest(payload)
    if digest_problem is not None:
        return None, digest_problem
    cap = snapshot_limits(settings).max_rows
    for key in ("positions", "pending_orders"):
        rows = payload.get(key)
        if isinstance(rows, list) and len(rows) > cap:
            return None, "too_many_rows"
    spread_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS")
    require_second = catalog_bool(settings, "ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ")
    return _interpret(
        payload,
        now_ms=now_ms,
        spread_ms=spread_ms,
        require_second=require_second,
    )


def _check_digest(payload: Mapping[str, object]) -> str | None:
    """Recompute sha256 over the canonical body. No HMAC."""
    stored = payload.get("body_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return "bad_document"
    if any(character not in "0123456789abcdef" for character in stored):
        return "bad_document"
    try:
        actual = hashlib.sha256(canonical_body_bytes(payload)).hexdigest()
    except (TypeError, ValueError):
        return "bad_document"
    if actual != stored:
        return "bad_digest"
    return None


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
    require_second: bool,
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
    generated, problem = _millis(payload.get("generated_at_ms"))
    if problem is not None or generated is None:
        return None, problem or "bad_type"
    if now_ms is not None and generated > now_ms:
        return None, "future_time"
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
    _ignored, received, problem = _sections(
        payload.get("sections"),
        payload.get("received_at_ms"),
        allow_missing=True,
    )
    if problem is not None or received is None:
        return None, problem or "bad_document"
    reasons, problem = _reasons(payload.get("incomplete_reasons"))
    if problem is not None or reasons is None:
        return None, problem or "bad_document"
    stored_complete = payload.get("complete")
    stored_orders = payload.get("order_sections_present")
    if not isinstance(stored_complete, bool) or not isinstance(stored_orders, bool):
        return None, "bad_type"
    if stored_complete is not (len(reasons) == 0):
        return None, "bad_document"
    if _too_late(as_of, written, now_ms) or _too_late(equity_ms, written, now_ms):
        return None, "future_time"
    for stamp in (*fetched.values(), *received.values()):
        if _too_late(stamp, written, now_ms):
            return None, "future_time"
    warnings, problem = _warning_list(payload.get("warnings"))
    if problem is not None or warnings is None:
        return None, problem or "bad_document"
    positions, problem = _positions(payload.get("positions"), sections, fetched, written, now_ms)
    if problem is not None or positions is None:
        return None, problem or "bad_document"
    if _stored_stops_disagree(positions):
        return None, "bad_document"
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
    if fee is not None and (fee <= 0 or fee > Decimal("0.1")):
        return None, "bad_liq_fee"
    mode, problem = _margin_mode(payload.get("new_margin_mode"))
    if problem is not None:
        return None, problem
    reread, problem = _parse_reread(payload.get("order_reread_ms"), written, now_ms)
    if problem is not None:
        return None, problem
    reread_recv, problem = _parse_reread(payload.get("order_reread_recv_ms"), written, now_ms)
    if problem is not None:
        return None, problem
    if reread is None and reread_recv is not None:
        return None, "bad_document"
    mode_raw = payload.get("multi_assets_mode")
    if not isinstance(mode_raw, bool) and mode_raw is not None:
        return None, "bad_type"
    recomputed = _recompute_reasons(
        reasons,
        positions,
        sections,
        fetched,
        received,
        reread,
        reread_recv,
        spread_ms,
        require_second=require_second,
        equity_ms=equity_ms,
        multi_assets=mode_raw,
    )
    as_of_used = min([as_of, *fetched.values()])
    equity_used = min(equity_ms, fetched["balance"]) if sections["balance"] else equity_ms
    if sections.get("account_summary") and "account_summary" in received:
        equity_used = min(equity_used, received["account_summary"])
    orders_complete = bool(stored_orders and sections["open_orders"] and sections["algo_orders"])
    structural = all(sections[name] for name in _REQUIRED_SECTIONS)
    complete = bool(stored_complete and structural and not recomputed and orders_complete)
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
        generated_at_ms=generated,
        warnings=warnings,
        received_at_ms=received,
    )
    return document, "ok" if complete else "incomplete"


def _warning_list(raw: object) -> tuple[tuple[str, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, "bad_type"
    found: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in _WARNING_CODES:
            return None, "bad_document"
        if item not in found:
            found.append(item)
    return tuple(found), None


def _sections(
    raw_sections: object,
    raw_fetched: object,
    *,
    allow_missing: bool = False,
) -> tuple[dict[str, bool] | None, dict[str, int] | None, str | None]:
    if allow_missing and raw_fetched is None:
        raw_fetched = {}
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
            if not (allow_missing and sections[name] and not present):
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
    guards, problem = _protective_stops(item.get("protective_stops"))
    if problem is not None:
        return None, problem
    fee, problem = _required_decimal(item.get("liq_fee_rate"), allow_zero=False)
    if problem is not None:
        return None, problem
    if cast(Decimal, fee) > Decimal("0.1"):
        return None, "bad_liq_fee"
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
            protective_stops=cast(tuple[_GuardStop, ...], guards),
            liq_fee_rate=cast(Decimal, fee),
        ),
        None,
    )


def _protective_stops(raw: object) -> tuple[tuple[_GuardStop, ...] | None, str | None]:
    """Read the per-order stops. Each row stands alone; quantities are not summed."""
    if not isinstance(raw, list):
        return None, "bad_type"
    rows: list[_GuardStop] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None, "bad_type"
        if set(item) != _GUARD_KEYS:
            if set(item) - _GUARD_KEYS:
                return None, "unknown_field"
            return None, "bad_document"
        close_position = item.get("close_position")
        if not isinstance(close_position, bool):
            return None, "bad_type"
        price, problem = _required_decimal(item.get("price"), allow_zero=False)
        if problem is not None:
            return None, problem
        qty, problem = _required_decimal(item.get("qty"), allow_zero=True)
        if problem is not None:
            return None, problem
        rows.append(
            _GuardStop(
                price=cast(Decimal, price),
                qty=cast(Decimal, qty),
                close_position=close_position,
            )
        )
    return tuple(rows), None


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
    received: Mapping[str, int] | None = None,
    reread_recv: tuple[int, int] | None = None,
) -> list[int]:
    """Fetch times that must sit inside the catalog spread.

    Required sections count when they were supplied. Symbol config and
    leverage brackets count only when the caller supplied them. Send and
    receive stamps both count, and so does a second order read.
    """
    stamps: list[int] = []
    for name in (
        "balance",
        "positions",
        "open_orders",
        "algo_orders",
        "symbol_config",
        "leverage_brackets",
        "account_summary",
    ):
        if sections.get(name):
            stamps.append(fetched[name])
            if received is not None and name in received:
                stamps.append(received[name])
    if reread is not None:
        stamps.extend(reread)
    if reread_recv is not None:
        stamps.extend(reread_recv)
    return stamps


def _spread_exceeds(stamps: Sequence[int], limit: int) -> bool:
    if len(stamps) < 2:
        return False
    return max(stamps) - min(stamps) > limit


def _reread_window_ok(received: Mapping[str, int], reread: tuple[int, int]) -> bool:
    """True when both second-read sends are strictly after the position receive."""
    if "positions" not in received:
        return False
    return reread[0] > received["positions"] and reread[1] > received["positions"]


def _positions_follow_orders(send: Mapping[str, int], received: Mapping[str, int]) -> bool:
    """True when the position send is strictly after both order receives.

    A missing section is not this check. An equal stamp is not strict.
    """
    needed = ("positions", "open_orders", "algo_orders")
    if any(name not in send or name not in received for name in needed):
        return True
    return send["positions"] > max(received["open_orders"], received["algo_orders"])


def _receives_follow_sends(
    sections: Mapping[str, bool],
    send: Mapping[str, int],
    received: Mapping[str, int],
) -> bool:
    """True when every supplied section has a receive at or after its send."""
    for name, flag in sections.items():
        if not flag:
            continue
        if name not in received or name not in send or received[name] < send[name]:
            return False
    return True


def _second_recv_follows(reread: tuple[int, int], reread_recv: tuple[int, int] | None) -> bool:
    if reread_recv is None:
        return False
    return reread_recv[0] >= reread[0] and reread_recv[1] >= reread[1]


def _recompute_reasons(
    reasons: tuple[str, ...],
    positions: Sequence[_PositionDoc],
    sections: Mapping[str, bool],
    fetched: Mapping[str, int],
    received: Mapping[str, int],
    reread: tuple[int, int] | None,
    reread_recv: tuple[int, int] | None,
    spread_ms: int,
    *,
    require_second: bool,
    equity_ms: int,
    multi_assets: bool | None,
) -> set[str]:
    found = set(reasons)
    if multi_assets is None:
        found.add("multi_assets_unknown")
    elif multi_assets is True:
        found.add("multi_assets_mode")
    if sections.get("account_summary"):
        send = fetched["account_summary"]
        recv = received.get("account_summary")
        if recv is None or recv < send or equity_ms > recv:
            found.add("order_window")
    if _spread_exceeds(_spread_stamps(sections, fetched, reread, received, reread_recv), spread_ms):
        found.add("fetch_spread")
    if not _receives_follow_sends(sections, fetched, received):
        found.add("order_window")
    present = all(
        name in fetched and name in received for name in ("positions", "open_orders", "algo_orders")
    )
    if require_second and present and reread is None:
        found.add("missing_second_read")
    if reread is not None and not _reread_window_ok(received, reread):
        found.add("order_window")
    if reread is not None and not _second_recv_follows(reread, reread_recv):
        found.add("order_window")
    if present and not _positions_follow_orders(fetched, received):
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
        _stop_fact_reasons(position, found)
    return found


def _stored_stops_disagree(positions: Sequence[_PositionDoc]) -> bool:
    """True when the stored aggregate stop and the per-order cover differ.

    Both prices have to be present. A missing aggregate or a book with no
    full cover is left to the recompute. Equal numbers agree, including
    ``49000`` and ``49000.0``. A difference rejects the file as
    ``bad_document`` before a context is built, so a refreshed digest cannot
    hide a worse price or a better one.
    """
    for position in positions:
        guard, listed = _independent_cover(position)
        if not listed or guard is None or position.stop is None:
            continue
        if _cmp(position.stop, guard) != 0:
            return True
    return False


def _independent_cover(position: _PositionDoc) -> tuple[Decimal | None, bool]:
    """Tightest stop whose own quantity or own close-all covers the position."""
    full = [
        row for row in position.protective_stops if row.close_position or _cmp(row.qty, position.qty) >= 0
    ]
    if not full:
        return None, False
    price = max(row.price for row in full) if position.side == "long" else min(row.price for row in full)
    return price, True


def _annotate_stop(position: _PositionDoc, stop: Decimal | None, found: set[str]) -> None:
    if stop is None:
        return
    liquidation = position.liquidation_price
    if liquidation is not None:
        beyond = _cmp(stop, liquidation) <= 0 if position.side == "long" else _cmp(stop, liquidation) >= 0
        if beyond:
            found.add("stop_beyond_liquidation")
    mark = position.mark
    if mark is not None:
        through = _cmp(stop, mark) >= 0 if position.side == "long" else _cmp(stop, mark) <= 0
        if through:
            found.add("stop_through_mark")


def _stop_fact_reasons(position: _PositionDoc, found: set[str]) -> None:
    """Recompute stop-versus-liquidation, stop-versus-mark, and partial qty.

    A stop covers the position only when that order's own quantity or its own
    close-all flag covers the full size. Partials do not lend quantity.
    The stored aggregate is checked for those facts. When that aggregate and
    the per-order cover price are both present and differ, the file is
    rejected as ``bad_document`` before this recompute, so a hand edit cannot
    hide a worse price.
    """
    guard_price, listed = _independent_cover(position)
    if position.protective_stops and not listed:
        found.add("stop_partial_qty")
    if (
        not position.close_position
        and position.stop_qty is not None
        and _cmp(position.stop_qty, position.qty) < 0
    ):
        found.add("stop_partial_qty")
    _annotate_stop(position, guard_price, found)
    _annotate_stop(position, position.stop, found)


def _block_reason(positions: Sequence[_PositionDoc]) -> str | None:
    symbols = [position.symbol for position in positions]
    if len(symbols) == len(set(symbols)):
        return None
    if any(position.position_side not in {None, "BOTH"} for position in positions):
        return "hedge_mode"
    return "duplicate_symbol"


def _to_context(document: _SnapshotDoc) -> AccountContext:
    resting = {item.symbol for item in document.pending}
    positions = tuple(_to_position(item, resting) for item in document.positions)
    pending = tuple(_to_pending(item) for item in document.pending)
    return AccountContext(
        wallet_usdt=_as_float(document.wallet),
        available_usdt=_as_float(document.available),
        as_of_ms=document.as_of_ms,
        equity_as_of_ms=document.equity_as_of_ms,
        positions=positions,
        complete=document.complete,
        risk_pct=None,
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


def _to_position(item: _PositionDoc, resting: set[str]) -> AccountPosition:
    price, listed = _independent_cover(item)
    covered = listed and _stop_qty_covers(item)
    return AccountPosition(
        symbol=item.symbol,
        side=item.side,
        qty=_as_float(item.qty),
        entry=_as_float(item.entry),
        last_seen_ms=item.last_seen_ms,
        stop=None if price is None else _as_float(price),
        stop_covered=covered,
        leverage=item.leverage,
        margin_mode=item.margin_mode,
        isolated_margin=None if item.isolated_margin is None else _as_float(item.isolated_margin),
        liquidation_price=None if item.liquidation_price is None else _as_float(item.liquidation_price),
        mark=None if item.mark is None else _as_float(item.mark),
        has_resting_entry=item.symbol in resting,
        liq_fee_rate=_as_float(item.liq_fee_rate),
        stop_exact=price,
        liquidation_exact=item.liquidation_price,
        mark_exact=item.mark,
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


@dataclass(frozen=True, slots=True)
class AccountMarker:
    """Sealed unusable-book marker. Not a snapshot and not a context."""

    reason: str
    _body: bytes = field(repr=False)
    _digest: str = field(repr=False)
    _seal: object = field(repr=False)


@dataclass(frozen=True, slots=True)
class AccountUse:
    """S3 assessment plus per-position coverage labels from one snapshot file."""

    load: AccountLoad
    assessment: AccountAssessment
    coverage: dict[str, str]


def build_unusable_marker(reason: str, *, written_at_ms: int) -> AccountMarker:
    """Seal a marker. A bad reason or clock is a programmer error and raises."""
    if reason not in MARKER_REASONS:
        raise ValueError("bad_reason")
    if isinstance(written_at_ms, bool) or not isinstance(written_at_ms, int) or written_at_ms < 0:
        raise ValueError("bad_time")
    payload: dict[str, object] = {
        "schema": MARKER_SCHEMA,
        "version": ACCOUNT_SNAPSHOT_VERSION,
        "reason": reason,
        "generated_at_ms": written_at_ms,
    }
    body, digest = sealed_document_bytes(payload)
    return AccountMarker(reason, body, digest, _issue_seal(body))


def write_account_marker(
    marker: object,
    directory: str | Path,
    *,
    settings: TraderSettings | None = None,
    mode: int = SNAPSHOT_FILE_MODE,
) -> Path:
    """Atomically write ``account_snapshot.marker.json``. Same modes as the snapshot."""
    if type(marker) is not AccountMarker:
        raise AccountSnapshotError("bad_type")
    sealed = _sealed_bytes(marker._seal)
    if sealed is None or sealed != marker._body:
        raise AccountSnapshotError("bad_type")
    if not _bytes_match_digest(marker._body, marker._digest):
        raise AccountSnapshotError("bad_type")
    checked = _snapshot_mode(mode)
    loaded = _settings(settings)
    if len(marker._body) > snapshot_limits(loaded).max_bytes:
        raise AccountSnapshotError("too_large")
    _replace_file(directory, MARKER_NAME, marker._body, checked)
    return Path(directory) / MARKER_NAME


def clear_account_marker(directory: str | Path) -> None:
    """Remove the marker. A missing marker is success. The snapshot is left in place."""
    dirfd = _open_directory(directory)
    try:
        _remove_marker(dirfd)
    finally:
        os.close(dirfd)


def _replace_file(directory: str | Path, name: str, payload: bytes, mode: int) -> None:
    dirfd = _open_directory(directory)
    temporary = ""
    try:
        temporary = ".account-snapshot." + os.urandom(8).hex() + ".tmp"
        _write_temp(dirfd, temporary, payload, mode)
        os.replace(temporary, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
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


def load_and_assess(
    directory: str | Path,
    settings: object,
    now_ms: int,
    atr_1h_by_symbol: Mapping[str, float] | None = None,
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
) -> AccountUse:
    """Load a snapshot and assess it on the caller's clock.

    ``now_ms`` is required. ``assess_account`` ages the section clocks.
    ``generated_at_ms`` is a second gate on the same ``ACCOUNT_SNAPSHOT_MAX_AGE_S``
    limit: exactly that age is fresh, and one millisecond past it is stale.
    A fresh publication time never clears a stale, incomplete, or unknown book.
    """
    loaded = require_settings(settings)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    result = load_account_context(directory, loaded, now_ms)
    assessment = assess_account(result.context, loaded, now_ms)
    labels: dict[str, str] = {}
    if result.context is None or result.generated_at_ms is None:
        return AccountUse(result, assessment, labels)
    from jarvise_trader.portfolio import coverage_label

    atrs = {} if atr_1h_by_symbol is None else atr_1h_by_symbol
    ticks = {} if tick_size_by_symbol is None else tick_size_by_symbol
    for position in result.context.positions:
        labels[position.symbol] = coverage_label(
            position,
            loaded,
            atrs.get(position.symbol),
            tick_size=ticks.get(position.symbol),
        )
    max_age_ms = catalog_int(loaded, "ACCOUNT_SNAPSHOT_MAX_AGE_S") * 1000
    generated = result.generated_at_ms
    generated_stale = now_ms < generated or now_ms - generated > max_age_ms
    reason = assessment.reason
    sizeable = assessment.sizeable
    if generated_stale and reason == "ok":
        reason = "snapshot_stale"
        sizeable = False
    aged = AccountAssessment(
        assessment.account,
        assessment.snapshot_stale or generated_stale,
        assessment.equity_stale,
        assessment.stale_symbols,
        assessment.unknown_risk,
        sizeable,
        reason,
    )
    return AccountUse(result, aged, labels)
